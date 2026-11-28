"""Concurrent requests and foreign-command observations."""

from __future__ import annotations

import asyncio

import httpx

from tests.conftest import Harness, pdu_settings, wait_for
from pdu_stub.main import app as pdu_app


async def test_concurrent_requests_never_exceed_limit(harness: Harness) -> None:
    await harness.set_limit(10)
    for index in range(10):
        pdu_settings(f"o{index}", stable_delay_s=10)

    responses = await asyncio.gather(
        *(
            harness.power_on(f"o{index}", peak=3, steady=1, wait=False)
            for index in range(10)
        )
    )
    accepted = [r for r in responses if r.status_code == 202]
    refused = [r for r in responses if r.status_code == 409]
    assert len(accepted) == 3
    assert len(refused) == 7
    for response in refused:
        assert response.json()["code"] == "insufficient_capacity"

    summary = await harness.branch()
    assert summary["used_amps"] == 9
    assert summary["remaining_amps"] == 1


async def test_concurrent_parallel_starts_all_fit(harness: Harness) -> None:
    await harness.set_limit(12)
    for index in range(4):
        pdu_settings(f"o{index}", stable_delay_s=10)

    responses = await asyncio.gather(
        *(harness.power_on(f"o{index}", peak=3, steady=1) for index in range(4))
    )
    assert [r.status_code for r in responses] == [202] * 4
    summary = await harness.branch()
    assert summary["used_amps"] == 12
    assert summary["remaining_amps"] == 0
    assert summary["waiting_outlets"] == []


async def test_external_command_forces_peak_to_stay_reserved(
    harness: Harness,
) -> None:
    # Our command is accepted but the outlet never becomes live. Later an
    # unrelated command switches it on. We must not claim that as our stable
    # start, because our own command's effect is still unclear.
    pdu_settings("o1", power_on_delay_s=999)
    await harness.set_limit(10)
    response = await harness.power_on("o1", peak=8, steady=2)
    assert response.json()["state"] == "starting"

    # Simulate a second, external command directly in the PDU stub.
    from pdu_stub.main import OutletSettings

    outlet = pdu_app.state.outlets["o1"]
    outlet.settings = OutletSettings(mode="ok", power_on_delay_s=0, stable_delay_s=0)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=pdu_app), base_url="http://pdu"
    ) as pdu:
        await pdu.post("/pdu/outlets/o1/power-on", json={})

    progress = await wait_for(
        lambda: harness.outlet("o1"),
        lambda body: body["outlet_power"] == "on",
    )
    assert progress["state"] in {"starting", "ack_timeout"}
    assert progress["reserved_amps"] == 8, progress["message"]
    assert (await harness.branch())["used_amps"] == 8
