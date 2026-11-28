from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field, model_validator


class OutletState(str, Enum):
    # Accepted, but the branch does not currently have room. No quota is held.
    WAITING_CAPACITY = "waiting_capacity"
    # Quota is held at peak current: command sent / acknowledgement pending.
    STARTING = "starting"
    # The acknowledgement was lost or timed out. Quota remains held at peak
    # until the PDU gives positive evidence about what happened.
    ACK_TIMEOUT = "ack_timeout"
    # Outlet is confirmed on. Quota is now counted at steady current.
    STABLE = "stable"
    # The PDU confirmed the command was not executed and is terminal. All quota
    # has been returned.
    RELEASED_NOT_EXECUTED = "released_not_executed"


# States in which a duplicate request must return the original progress.
ACTIVE_STATES = frozenset(
    {
        OutletState.WAITING_CAPACITY,
        OutletState.STARTING,
        OutletState.ACK_TIMEOUT,
        OutletState.STABLE,
    }
)
TRANSIENT_STATES = frozenset({OutletState.STARTING, OutletState.ACK_TIMEOUT})


class LimitUpdate(BaseModel):
    limit_amps: float = Field(gt=0, allow_inf_nan=False)


class PowerOnRequest(BaseModel):
    peak_amps: float = Field(gt=0, allow_inf_nan=False)
    steady_amps: float = Field(ge=0, allow_inf_nan=False)
    # If the branch is full, wait for quota by default. Setting this to false
    # turns a full branch into an immediate 409 response.
    wait_for_capacity: bool = True

    @model_validator(mode="after")
    def _steady_not_above_peak(self) -> "PowerOnRequest":
        if self.steady_amps > self.peak_amps:
            raise ValueError("steady_amps must be less than or equal to peak_amps")
        return self


class OutletProgress(BaseModel):
    outlet_id: str
    state: OutletState
    attempt: int
    command_id: str
    peak_amps: float
    steady_amps: float
    reserved_amps: float
    ack_received: bool
    outlet_power: str | None = None
    outlet_stable: bool | None = None
    message: str
    created_at: datetime
    updated_at: datetime
    last_checked_at: datetime | None = None


class BranchSummary(BaseModel):
    limit_amps: float | None
    used_amps: float
    remaining_amps: float | None
    peak_reserved_amps: float
    steady_reserved_amps: float
    waiting_outlets: list[str]
    outlets: list[OutletProgress]
