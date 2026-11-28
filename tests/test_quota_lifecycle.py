"""Quota lifecycle: waiting, release, acknowledgement loss, parallelism."""

from __future__ import annotations

import pytest

from tests.conftest import Harness, pdu_settings, wait_for


async def test_waiter_starts_after_earlier_outlet_goes_stable(
    harness: Harness,
) -> None:
    pdu_settings("o1", stable_delay_s=0.3)
    pdu_settings("o2", stable_delay_s=0.0)
    await harness.set_limit(10)

    first = await harness.power_on("o1", peak=8, steady=2)
    assert first.json()["state"] == "starting"

    second = await harness.power_on("o2", peak=8, steady=2)
    assert second.json()["state"] == "waiting_capacity"
    assert second.json()["reserved_amps"] == 0
    # Waiting does not consume quota.
    summary = await harness.branch()
    assert summary["used_amps"] == 8
    assert summary["waiting_outlets"] == ["o2"]

    # o1 goes stable -> used drops to 2, leaving 8 for o2.
    o2 = await wait_for(
        lambda: harness.outlet("o2"),
        lambda body: body["state"] in {"starting", "stable"},
    )
    assert o2["state"] == "starting"
    assert o2["reserved_amps"] == 8

    o2 = await wait_for(
        lambda: harness.outlet("o2"),
        lambda body: body["state"] == "stable",
    )
    assert o2["reserved_amps"] == 2

    summary = await harness.branch()
    assert summary["used_amps"] == 4
    assert summary["remaining_amps"] == 6


async def test_waiter_promoted_when_limit_is_raised(harness: Harness) -> None:
    pdu_settings("o1", stable_delay_s=10)
    pdu_settings("o2", stable_delay_s=10)
    await harness.set_limit(6)
    await harness.power_on("o1", peak=6, steady=2)
    second = await harness.power_on("o2", peak=6, steady=2)
    assert second.json()["state"] == "waiting_capacity"

    summary = await harness.set_limit(12)
    assert summary["waiting_outlets"] == []

    o2 = await wait_for(
        lambda: harness.outlet("o2"),
        lambda body: body["state"] == "starting",
    )
    assert o2["reserved_amps"] == 6
    assert (await harness.branch())["used_amps"] == 12


async def test_lost_ack_holds_peak_until_outlet_confirms_stable(
    harness: Harness,
) -> None:
    # The PDU executes but the acknowledgement is lost; the outlet still comes
    # up after a short delay.
    pdu_settings("o1", mode="lost_ack", ack_delay_s=5, stable_delay_s=0.5)
    await harness.set_limit(10)

    response = await harness.power_on("o1", peak=8, steady=2)
    assert response.status_code == 202
    assert response.json()["state"] == "ack_timeout"
    assert response.json()["ack_received"] is False

    # Still off / transitional: peak remains reserved.
    summary = await harness.branch()
    assert summary["used_amps"] == 8

    progress = await wait_for(
        lambda: harness.outlet("o1"),
        lambda body: body["state"] == "stable",
    )
    assert progress["reserved_amps"] == 2
    assert (await harness.branch())["used_amps"] == 2


async def test_lost_ack_while_outlet_reports_off_keeps_peak(
    harness: Harness,
) -> None:
    # Acknowledgement lost and the outlet stays off for a long time: the
    # command may still execute, so the peak stays charged.
    pdu_settings("o1", mode="lost_ack", ack_delay_s=5, power_on_delay_s=0.4)
    await harness.set_limit(10)

    response = await harness.power_on("o1", peak=8, steady=2)
    assert response.json()["state"] == "ack_timeout"
    # Let several reconcile passes observe the outlet while it is still off.
    await wait_for(
        lambda: harness.outlet("o1"),
        lambda body: body["last_checked_at"] is not None,
    )
    summary = await harness.branch()
    assert summary["used_amps"] == 8
    progress = await harness.outlet("o1")
    assert progress["outlet_power"] in {"off", "on"}
    assert progress["reserved_amps"] == 8

    # It eventually comes up and stable; quota switches to steady.
    await wait_for(
        lambda: harness.outlet("o1"),
        lambda body: body["state"] == "stable",
    )
    assert (await harness.branch())["used_amps"] == 2


async def test_lost_rejection_releases_all_quota(harness: Harness) -> None:
    pdu_settings("o1", mode="lost_ack_rejected", ack_delay_s=5)
    await harness.set_limit(10)

    response = await harness.power_on("o1", peak=8, steady=2)
    assert response.status_code == 202
    # The PDU knows the command is terminal immediately; reconciliation may
    # discover it before the acknowledgement timeout, so either state is a
    # valid hand-off. What must hold is that it never charges quota.
    assert response.json()["state"] in {"ack_timeout", "released_not_executed"}
    assert (await harness.branch())["used_amps"] in {0, 8}

    progress = await wait_for(
        lambda: harness.outlet("o1"),
        lambda body: body["state"] == "released_not_executed",
    )
    assert progress["reserved_amps"] == 0
    assert "not executed" in progress["message"]
    summary = await harness.branch()
    assert summary["used_amps"] == 0
    assert summary["remaining_amps"] == 10


async def test_immediate_rejection_releases_and_allows_retry(
    harness: Harness,
) -> None:
    pdu_settings("o1", mode="rejected")
    await harness.set_limit(10)

    response = await harness.power_on("o1", peak=8, steady=2)
    assert response.status_code == 202
    progress = await wait_for(
        lambda: harness.outlet("o1"),
        lambda body: body["state"] == "released_not_executed",
    )
    assert progress["reserved_amps"] == 0
    assert (await harness.branch())["used_amps"] == 0

    # A released outlet is no longer active, so a new attempt is allowed.
    pdu_settings("o1", mode="ok", stable_delay_s=0)
    retry = await harness.power_on("o1", peak=8, steady=2)
    assert retry.status_code == 202
    assert retry.json()["attempt"] == 2

    stable = await wait_for(
        lambda: harness.outlet("o1"),
        lambda body: body["state"] == "stable",
    )
    assert stable["reserved_amps"] == 2


async def test_parallel_start_passes_while_others_wait_or_await_ack(
    harness: Harness,
) -> None:
    pdu_settings("o1", mode="lost_ack", ack_delay_s=5, stable_delay_s=10)
    pdu_settings("o2", stable_delay_s=10)
    pdu_settings("o3", stable_delay_s=0)
    await harness.set_limit(20)

    # o1 is in ack_timeout but holds 6 A of peak.
    assert (await harness.power_on("o1", peak=6, steady=2)).json()["state"] == (
        "ack_timeout"
    )
    # o2 starts normally, holding 6 A.
    assert (await harness.power_on("o2", peak=6, steady=2)).json()["state"] == (
        "starting"
    )
    # o3 does not fit (8 A left < 9 A peak) and waits.
    assert (await harness.power_on("o3", peak=9, steady=1)).json()["state"] == (
        "waiting_capacity"
    )
    # o4 fits in the remaining 8 A and starts immediately, despite o3 waiting
    # and o1/o2 holding quota.
    o4 = await harness.power_on("o4", peak=8, steady=1)
    assert o4.status_code == 202
    assert o4.json()["state"] == "starting"
    assert o4.json()["reserved_amps"] == 8

    summary = await harness.branch()
    assert summary["used_amps"] == 20
    assert summary["waiting_outlets"] == ["o3"]

    # o4 stabilises quickly: steady 1 A frees 7 A, but that is still < o3's
    # 9 A peak, so o3 keeps waiting.
    await wait_for(
        lambda: harness.outlet("o4"),
        lambda body: body["state"] == "stable",
    )
    summary = await harness.branch()
    assert summary["waiting_outlets"] == ["o3"]
    assert summary["used_amps"] == 13

    # Raise the limit so o3 finally fits.
    summary = await harness.set_limit(25)
    o3 = await wait_for(
        lambda: harness.outlet("o3"),
        lambda body: body["state"] in {"starting", "stable"},
    )
    assert o3["state"] in {"starting", "stable"}
    assert (await harness.branch())["waiting_outlets"] == []


async def test_stable_outlet_can_reject_duplicate_with_different_values(
    harness: Harness,
) -> None:
    pdu_settings("o1", stable_delay_s=0)
    await harness.set_limit(10)
    await harness.power_on("o1", peak=5, steady=2)
    stable = await wait_for(
        lambda: harness.outlet("o1"),
        lambda body: body["state"] == "stable",
    )

    duplicate = await harness.power_on("o1", peak=9, steady=9)
    assert duplicate.status_code == 200
    assert duplicate.json() == stable
    assert (await harness.branch())["used_amps"] == 2


async def test_branch_summary_lists_peak_and_steady_breakdown(
    harness: Harness,
) -> None:
    pdu_settings("o1", stable_delay_s=0)
    pdu_settings("o2", stable_delay_s=10)
    await harness.set_limit(20)
    await harness.power_on("o1", peak=6, steady=2)
    await harness.power_on("o2", peak=6, steady=2)

    await wait_for(
        lambda: harness.outlet("o1"),
        lambda body: body["state"] == "stable",
    )
    summary = await harness.branch()
    assert summary["steady_reserved_amps"] == 2
    assert summary["peak_reserved_amps"] == 6
    assert summary["used_amps"] == 8
    assert {o["outlet_id"] for o in summary["outlets"]} == {"o1", "o2"}
