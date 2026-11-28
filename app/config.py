from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    """Runtime settings, all overridable through environment variables."""

    pdu_base_url: str = "http://localhost:8001"
    # How long the API waits for the PDU's power-on acknowledgement.
    pdu_ack_timeout_s: float = 1.0
    # Timeout for status / command lookups.
    pdu_http_timeout_s: float = 2.0
    # How often reservations are reconciled with the PDU.
    reconcile_interval_s: float = 0.1

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            pdu_base_url=os.getenv("PDU_BASE_URL", cls.pdu_base_url),
            pdu_ack_timeout_s=float(
                os.getenv("PDU_ACK_TIMEOUT_S", str(cls.pdu_ack_timeout_s))
            ),
            pdu_http_timeout_s=float(
                os.getenv("PDU_HTTP_TIMEOUT_S", str(cls.pdu_http_timeout_s))
            ),
            reconcile_interval_s=float(
                os.getenv("RECONCILE_INTERVAL_S", str(cls.reconcile_interval_s))
            ),
        )
