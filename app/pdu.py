"""PDU HTTP client used by the restoration service."""

from __future__ import annotations

import httpx


class PduClient:
    """Thin async client for the PDU endpoints the service depends on.

    ``power_on`` deliberately uses a short, caller-supplied timeout: a timeout
    means the acknowledgement was lost, not that the command failed. Callers
    must reconcile with the outlet and command status endpoints afterwards.
    """

    def __init__(
        self,
        base_url: str,
        default_timeout_s: float = 2.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=default_timeout_s,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def power_on(
        self, outlet_id: str, command_id: str, ack_timeout_s: float
    ) -> dict:
        response = await self._client.post(
            f"/pdu/outlets/{outlet_id}/power-on",
            json={"command_id": command_id},
            timeout=ack_timeout_s,
        )
        response.raise_for_status()
        return response.json()

    async def get_outlet(self, outlet_id: str) -> dict | None:
        response = await self._client.get(f"/pdu/outlets/{outlet_id}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def get_command(self, outlet_id: str, command_id: str) -> dict | None:
        response = await self._client.get(
            f"/pdu/outlets/{outlet_id}/commands/{command_id}"
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()
