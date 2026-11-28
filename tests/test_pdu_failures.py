"""Unreachable / failing PDU: ambiguity must keep the peak charge."""

from __future__ import annotations

import httpx

from app.config import Settings
from app.main import create_app
from app.pdu import PduClient
from tests.conftest import Harness, wait_for
from pdu_stub.main import app as pdu_app


class _FlakyTransport(httpx.AsyncBaseTransport):
    """Fails status reads while allowing power-on to reach the stub."""

    def __init__(self) -> None:
        self.inner = httpx.ASGITransport(app=pdu_app)
        self.fail_reads = True
        self.power_on_calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/power-on"):
            self.power_on_calls += 1
            # Let the command reach the outlet but drop the response.
            await self.inner.handle_async_request(request)
            raise httpx.ReadTimeout("ack dropped", request=request)
        if self.fail_reads:
            raise httpx.ConnectError("PDU unreachable", request=request)
        return await self.inner.handle_async_request(request)


async def test_unreachable_pdu_keeps_peak_reserved_and_recovers() -> None:
    transport = _FlakyTransport()
    settings = Settings(
        pdu_base_url="http://pdu",
        pdu_ack_timeout_s=0.1,
        pdu_http_timeout_s=0.2,
        reconcile_interval_s=0.02,
    )
    pdu_client = PduClient(
        settings.pdu_base_url,
        default_timeout_s=settings.pdu_http_timeout_s,
        transport=transport,
    )
    app = create_app(settings=settings, pdu_client=pdu_client)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://rest"
        ) as client:
            harness = Harness(client=client, restore=app.state.service)
            await harness.set_limit(10)
            response = await harness.power_on("o1", peak=8, steady=2)
            assert response.status_code == 202
            assert response.json()["state"] == "ack_timeout"
            assert transport.power_on_calls == 1

            # Status reads fail: the outlet was actually switched on, but we
            # cannot see it. The peak must stay reserved.
            progress = await wait_for(
                lambda: harness.outlet("o1"),
                lambda body: body["last_checked_at"] is not None,
            )
            assert progress["state"] == "ack_timeout"
            assert progress["reserved_amps"] == 8
            assert (await harness.branch())["used_amps"] == 8

            # PDU recovers; reconciliation observes the stable outlet.
            transport.fail_reads = False
            progress = await wait_for(
                lambda: harness.outlet("o1"),
                lambda body: body["state"] == "stable",
            )
            assert progress["reserved_amps"] == 2
            summary = await harness.branch()
            assert summary["used_amps"] == 2
    await pdu_client.aclose()
