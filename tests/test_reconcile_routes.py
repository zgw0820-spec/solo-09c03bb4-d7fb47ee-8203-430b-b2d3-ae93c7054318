"""Independent evidence routes and per-outlet in-flight caps.

These tests pin the two reconciliation fixes:

* an outlet-status failure must not block the command record route, and vice
  versa — positive evidence from either route updates the quota on its own;
* each outlet may have at most one in-flight status request and one in-flight
  command request, even when the PDU is slow and reconcile passes keep firing.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.pdu import PduClient
from tests.conftest import Harness, pdu_settings, wait_for
from pdu_stub.main import app as pdu_app


class _ControlledTransport(httpx.AsyncBaseTransport):
    """ASGI transport with per-route failures, delays and concurrency probes."""

    def __init__(
        self,
        *,
        outlet_error: bool = False,
        command_error: bool = False,
        outlet_delay_s: float = 0.0,
        command_delay_s: float = 0.0,
        drop_power_on_ack: bool = True,
    ) -> None:
        self.inner = httpx.ASGITransport(app=pdu_app)
        self.outlet_error = outlet_error
        self.command_error = command_error
        self.outlet_delay_s = outlet_delay_s
        self.command_delay_s = command_delay_s
        self.drop_power_on_ack = drop_power_on_ack

        self.power_on_calls = 0
        self.outlet_calls = 0
        self.command_calls = 0
        self.outlet_active = 0
        self.command_active = 0
        self.outlet_peak = 0
        self.command_peak = 0

    def _kind(self, path: str) -> str:
        if path.endswith("/power-on"):
            return "power_on"
        if "/commands/" in path:
            return "command"
        return "outlet"

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        kind = self._kind(request.url.path)

        if kind == "power_on":
            self.power_on_calls += 1
            # Deliver the command to the outlet exactly once, then drop the
            # response so the service treats the acknowledgement as lost.
            response = await self.inner.handle_async_request(request)
            if self.drop_power_on_ack:
                raise httpx.ReadTimeout("ack dropped", request=request)
            return response

        if kind == "outlet":
            self.outlet_calls += 1
            self.outlet_active += 1
            self.outlet_peak = max(self.outlet_peak, self.outlet_active)
            try:
                if self.outlet_delay_s:
                    await asyncio.sleep(self.outlet_delay_s)
                if self.outlet_error:
                    raise httpx.ConnectError(
                        "outlet status unreachable", request=request
                    )
                return await self.inner.handle_async_request(request)
            finally:
                self.outlet_active -= 1

        # command record route
        self.command_calls += 1
        self.command_active += 1
        self.command_peak = max(self.command_peak, self.command_active)
        try:
            if self.command_delay_s:
                await asyncio.sleep(self.command_delay_s)
            if self.command_error:
                raise httpx.ConnectError(
                    "command record unreachable", request=request
                )
            return await self.inner.handle_async_request(request)
        finally:
            self.command_active -= 1


def _build_app(transport: _ControlledTransport) -> tuple:
    settings = Settings(
        pdu_base_url="http://pdu",
        pdu_ack_timeout_s=0.15,
        pdu_http_timeout_s=0.3,
        reconcile_interval_s=0.02,
    )
    pdu_client = PduClient(
        settings.pdu_base_url,
        default_timeout_s=settings.pdu_http_timeout_s,
        transport=transport,
    )
    app = create_app(settings=settings, pdu_client=pdu_client)
    return app, pdu_client


async def test_status_endpoint_failing_command_route_releases_quota() -> None:
    """The lost rejection receipt is recovered via the command record alone."""
    pdu_settings("o1", mode="lost_ack_rejected", ack_delay_s=30)
    transport = _ControlledTransport(outlet_error=True)
    app, pdu_client = _build_app(transport)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://rest"
        ) as client:
            harness = Harness(client=client, restore=app.state.service)
            await harness.set_limit(10)
            response = await harness.power_on("o1", peak=8, steady=2)
            # Reconciliation may discover the terminal record before the ack
            # timeout fires; either hand-off is valid as long as quota resolves.
            assert response.json()["state"] in {
                "ack_timeout",
                "released_not_executed",
            }

            # Status endpoint keeps failing; the command endpoint must prove
            # terminal non-execution on its own and release everything.
            progress = await wait_for(
                lambda: harness.outlet("o1"),
                lambda body: body["state"] == "released_not_executed",
            )
            assert progress["reserved_amps"] == 0
            summary = await harness.branch()
            assert summary["used_amps"] == 0
            assert summary["remaining_amps"] == 10

            # Only one status request in flight at a time despite retries.
            assert transport.outlet_peak <= 1
            assert transport.command_peak <= 1
            assert transport.command_calls >= 1
    await pdu_client.aclose()


async def test_command_endpoint_failing_outlet_route_confirms_stable() -> None:
    """A stable outlet drops the charge to steady even if command lookup 500s."""
    pdu_settings(
        "o1", mode="lost_ack", ack_delay_s=30, stable_delay_s=0.3
    )
    transport = _ControlledTransport(command_error=True)
    app, pdu_client = _build_app(transport)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://rest"
        ) as client:
            harness = Harness(client=client, restore=app.state.service)
            await harness.set_limit(10)
            await harness.power_on("o1", peak=8, steady=2)

            progress = await wait_for(
                lambda: harness.outlet("o1"),
                lambda body: body["state"] == "stable",
            )
            assert progress["reserved_amps"] == 2
            assert progress["outlet_power"] == "on"
            assert progress["outlet_stable"] is True
            summary = await harness.branch()
            assert summary["used_amps"] == 2
            assert summary["remaining_amps"] == 8

            assert transport.command_peak <= 1
            assert transport.outlet_peak <= 1
    await pdu_client.aclose()


async def test_slow_status_route_does_not_block_command_route() -> None:
    """Quota is released by the fast command route while status polls hang."""
    pdu_settings("o1", mode="lost_ack_rejected", ack_delay_s=30)
    # Each outlet-status call hangs far beyond the HTTP timeout; reconcile
    # passes fire every 0.02 s while the first one is still in flight.
    transport = _ControlledTransport(outlet_delay_s=5.0)
    app, pdu_client = _build_app(transport)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://rest"
        ) as client:
            harness = Harness(client=client, restore=app.state.service)
            await harness.set_limit(10)
            await harness.power_on("o1", peak=8, steady=2)

            loop = asyncio.get_running_loop()
            started = loop.time()
            progress = await wait_for(
                lambda: harness.outlet("o1"),
                lambda body: body["state"] == "released_not_executed",
                timeout_s=3.0,
            )
            elapsed = loop.time() - started
            assert progress["reserved_amps"] == 0
            # The command route answered on its own; release must not wait for
            # the 5 s outlet-status calls.
            assert elapsed < 2.0, elapsed

            # No duplicate in-flight status requests while one is hanging.
            assert transport.outlet_peak == 1
            assert transport.command_peak == 1
    await pdu_client.aclose()


async def test_queued_outlet_promoted_on_command_route_evidence() -> None:
    """Evidence from either route frees quota and starts a queued outlet at once."""
    pdu_settings("o1", mode="lost_ack_rejected", ack_delay_s=30)
    pdu_settings("o2", mode="ok", stable_delay_s=0.0)
    transport = _ControlledTransport(outlet_error=True)
    app, pdu_client = _build_app(transport)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://rest"
        ) as client:
            harness = Harness(client=client, restore=app.state.service)
            service = app.state.service
            # Pause reconciliation so o1 cannot be released before o2 queues.
            service._task.cancel()
            try:
                await service._task
            except asyncio.CancelledError:
                pass
            service._task = None

            await harness.set_limit(10)
            first = await harness.power_on("o1", peak=8, steady=2)
            assert first.json()["state"] == "ack_timeout"
            queued = await harness.power_on("o2", peak=8, steady=2)
            assert queued.json()["state"] == "waiting_capacity"

            # One explicit reconcile pass: the command route releases o1 even
            # though the status route is down, and o2 is promoted at once.
            await service.reconcile_once()
            o2 = await wait_for(
                lambda: harness.outlet("o2"),
                lambda body: body["reserved_amps"] == 8,
            )
            assert o2["state"] in {"starting", "ack_timeout", "stable"}
            summary = await harness.branch()
            assert summary["waiting_outlets"] == []
            # o1's original command plus o2's promoted power-on: exactly two.
            assert transport.power_on_calls == 2
    await pdu_client.aclose()


async def test_missing_evidence_keeps_peak_with_one_inflight_each() -> None:
    """Both routes failing leaves the peak reserved, without request pile-up."""
    pdu_settings("o1", mode="lost_ack", ack_delay_s=30, power_on_delay_s=999)
    transport = _ControlledTransport(outlet_error=True, command_error=True)
    app, pdu_client = _build_app(transport)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://rest"
        ) as client:
            harness = Harness(client=client, restore=app.state.service)
            await harness.set_limit(10)
            await harness.power_on("o1", peak=8, steady=2)

            await wait_for(
                lambda: harness.outlet("o1"),
                lambda body: body["last_checked_at"] is not None,
            )
            # Let several reconcile passes retry both routes.
            await asyncio.sleep(0.4)
            progress = await harness.outlet("o1")
            assert progress["state"] == "ack_timeout"
            assert progress["reserved_amps"] == 8
            assert (await harness.branch())["used_amps"] == 8

            assert transport.outlet_peak == 1
            assert transport.command_peak == 1
    await pdu_client.aclose()
