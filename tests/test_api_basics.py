from __future__ import annotations

import pytest

from tests.conftest import Harness, pdu_settings, wait_for


async def test_limit_must_be_set_before_power_on(harness: Harness) -> None:
    response = await harness.power_on("o1", peak=5, steady=2)
    assert response.status_code == 409
    assert response.json()["code"] == "branch_limit_not_set"

    summary = await harness.set_limit(20)
    assert summary["limit_amps"] == 20
    assert summary["remaining_amps"] == 20


async def test_peak_is_reserved_on_start_and_steady_after_stable(
    harness: Harness,
) -> None:
    pdu_settings("o1", power_on_delay_s=0.0, stable_delay_s=0.0)
    await harness.set_limit(20)

    response = await harness.power_on("o1", peak=8, steady=3)
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["state"] == "starting"
    assert body["reserved_amps"] == 8

    summary = await harness.branch()
    assert summary["used_amps"] == 8
    assert summary["remaining_amps"] == 12

    progress = await wait_for(
        lambda: harness.outlet("o1"),
        lambda body: body["state"] == "stable",
    )
    assert progress["reserved_amps"] == 3
    summary = await harness.branch()
    assert summary["used_amps"] == 3
    assert summary["remaining_amps"] == 17


async def test_duplicate_while_waiting_or_on_returns_original(
    harness: Harness,
) -> None:
    pdu_settings("o1", stable_delay_s=10)
    await harness.set_limit(10)
    first = await harness.power_on("o1", peak=6, steady=2)
    assert first.status_code == 202
    original = first.json()

    duplicate = await harness.power_on("o1", peak=9, steady=1)
    assert duplicate.status_code == 200
    assert duplicate.json() == original

    # Only one command was ever sent, and the reservation did not grow.
    summary = await harness.branch()
    assert summary["used_amps"] == 6


async def test_duplicate_while_ack_timeout_returns_original(
    harness: Harness,
) -> None:
    pdu_settings("o1", mode="lost_ack", ack_delay_s=5, stable_delay_s=10)
    await harness.set_limit(10)
    first = await harness.power_on("o1", peak=6, steady=2)
    assert first.status_code == 202
    assert first.json()["state"] == "ack_timeout"

    duplicate = await harness.power_on("o1", peak=7, steady=1)
    assert duplicate.status_code == 200
    assert duplicate.json()["state"] == "ack_timeout"
    assert duplicate.json()["peak_amps"] == 6

    summary = await harness.branch()
    assert summary["used_amps"] == 6


async def test_branch_limit_validation(harness: Harness) -> None:
    for payload in (
        {"limit_amps": 0},
        {"limit_amps": -1},
        {"limit_amps": "not-a-number"},
        {},
    ):
        response = await harness.client.put("/branch/limit", json=payload)
        assert response.status_code == 422


async def test_power_on_validation(harness: Harness) -> None:
    await harness.set_limit(10)
    bad = [
        {"peak_amps": 0, "steady_amps": 0},
        {"peak_amps": 2, "steady_amps": 3},
        {"peak_amps": -1, "steady_amps": 0},
        {"steady_amps": 1},
    ]
    for payload in bad:
        response = await harness.client.post("/outlets/x/power-on", json=payload)
        assert response.status_code == 422, payload


async def test_unknown_outlet_is_404(harness: Harness) -> None:
    response = await harness.client.get("/outlets/nope")
    assert response.status_code == 404


async def test_refuse_when_full_without_waiting(harness: Harness) -> None:
    pdu_settings("o1", stable_delay_s=10)
    await harness.set_limit(10)
    assert (await harness.power_on("o1", peak=8, steady=2)).status_code == 202

    refused = await harness.power_on("o2", peak=5, steady=2, wait=False)
    assert refused.status_code == 409
    assert refused.json()["code"] == "insufficient_capacity"
    assert refused.json()["remaining_amps"] == 2
    # Refusal leaves no trace and reserves nothing.
    assert (await harness.client.get("/outlets/o2")).status_code == 404
    assert (await harness.branch())["used_amps"] == 8


async def test_limit_cannot_be_lowered_below_reserved(harness: Harness) -> None:
    pdu_settings("o1", stable_delay_s=10)
    await harness.set_limit(10)
    await harness.power_on("o1", peak=8, steady=2)

    response = await harness.client.put("/branch/limit", json={"limit_amps": 5})
    assert response.status_code == 409
    assert response.json()["code"] == "limit_below_usage"
    assert response.json()["used_amps"] == 8

    # Exactly the reserved current is allowed.
    response = await harness.client.put("/branch/limit", json={"limit_amps": 8})
    assert response.status_code == 200
    assert response.json()["remaining_amps"] == 0
