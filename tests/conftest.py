from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Callable

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.pdu import PduClient
from pdu_stub.main import app as pdu_app


@pytest.fixture(autouse=True)
def _reset_stub() -> None:
    pdu_app.state.outlets = {}


def pdu_settings(outlet_id: str, **overrides: Any) -> None:
    """Configure the stand-in outlet directly (sync, no HTTP round-trip)."""
    from pdu_stub.main import OutletSettings, OutletRecord

    record = pdu_app.state.outlets.get(outlet_id) or OutletRecord(
        outlet_id=outlet_id,
        settings=OutletSettings(),
    )
    record.settings = OutletSettings(**overrides)
    pdu_app.state.outlets[outlet_id] = record


@dataclass
class Harness:
    client: httpx.AsyncClient
    restore: Any

    async def set_limit(self, amps: float) -> dict:
        response = await self.client.put("/branch/limit", json={"limit_amps": amps})
        assert response.status_code == 200, response.text
        return response.json()

    async def power_on(
        self,
        outlet_id: str,
        peak: float,
        steady: float,
        *,
        wait: bool = True,
    ) -> httpx.Response:
        return await self.client.post(
            f"/outlets/{outlet_id}/power-on",
            json={
                "peak_amps": peak,
                "steady_amps": steady,
                "wait_for_capacity": wait,
            },
        )

    async def outlet(self, outlet_id: str) -> dict:
        response = await self.client.get(f"/outlets/{outlet_id}")
        assert response.status_code == 200, response.text
        return response.json()

    async def branch(self) -> dict:
        response = await self.client.get("/branch")
        assert response.status_code == 200, response.text
        return response.json()


@pytest.fixture
async def harness() -> Any:
    settings = Settings(
        pdu_base_url="http://pdu",
        pdu_ack_timeout_s=0.15,
        pdu_http_timeout_s=0.5,
        reconcile_interval_s=0.02,
    )
    pdu_client = PduClient(
        settings.pdu_base_url,
        default_timeout_s=settings.pdu_http_timeout_s,
        transport=httpx.ASGITransport(app=pdu_app),
    )
    app = create_app(settings=settings, pdu_client=pdu_client)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://rest"
        ) as client:
            yield Harness(client=client, restore=app.state.service)
    await pdu_client.aclose()


async def wait_for(
    probe: Callable[[], Any],
    predicate: Callable[[Any], bool],
    *,
    timeout_s: float = 3.0,
    interval_s: float = 0.02,
) -> Any:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    last = None
    while loop.time() < deadline:
        last = await probe()
        if predicate(last):
            return last
        await asyncio.sleep(interval_s)
    raise AssertionError(f"condition not met before timeout; last={last!r}")
