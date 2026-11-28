"""A small local PDU stand-in.

It models one relay per outlet and a configurable power-on command, so the
restoration API can be exercised against delayed starts, lost acknowledgements
and rejected commands without any real hardware.

This service is only meant for local development and the Docker Compose demo.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

Mode = Literal["ok", "delayed", "lost_ack", "rejected", "lost_ack_rejected"]


class OutletSettings(BaseModel):
    mode: Mode = "ok"
    # How long the power-on endpoint waits before answering. Lost-ack modes
    # intentionally answer far beyond the API's acknowledgement timeout.
    ack_delay_s: float = Field(default=0.0, ge=0)
    # Delay between command execution and the outlet becoming live.
    power_on_delay_s: float = Field(default=0.0, ge=0)
    # Extra time after the outlet is live before it is reported stable.
    stable_delay_s: float = Field(default=0.0, ge=0)
    # Read-side fault injection (used to demo reconciliation resilience):
    # when set, the outlet status endpoint sleeps / fails while the command
    # record endpoint keeps working, and vice versa.
    outlet_status_delay_s: float = Field(default=0.0, ge=0)
    outlet_status_fail: bool = False
    command_status_delay_s: float = Field(default=0.0, ge=0)
    command_status_fail: bool = False


class PowerOnBody(BaseModel):
    command_id: str | None = None


class CommandRecord(BaseModel):
    command_id: str
    mode: Mode
    created_at: float
    power_on_at: float
    stable_at: float
    ack_delay_s: float
    reason: str | None = None


class OutletRecord(BaseModel):
    outlet_id: str
    settings: OutletSettings
    commands: list[CommandRecord] = Field(default_factory=list)


app = FastAPI(title="PDU stand-in", version="0.1.0")
app.state.outlets = {}


def _outlet(outlet_id: str) -> OutletRecord:
    outlet = app.state.outlets.get(outlet_id)
    if outlet is None:
        outlet = OutletRecord(outlet_id=outlet_id, settings=OutletSettings())
        app.state.outlets[outlet_id] = outlet
    return outlet


def _command_status(command: CommandRecord, now: float) -> tuple[str, bool, bool]:
    """Return (status, executed, terminal)."""
    if command.mode in ("rejected", "lost_ack_rejected"):
        return "not_executed_terminal", False, True
    if now < command.power_on_at:
        return "pending", False, False
    if now < command.stable_at:
        return "starting", True, False
    return "stable", True, False


def _outlet_status(outlet: OutletRecord, now: float) -> dict:
    latest = outlet.commands[-1] if outlet.commands else None
    power = "off"
    stable = False
    last_command = None
    if latest is not None:
        status, executed, terminal = _command_status(latest, now)
        last_command = {
            "command_id": latest.command_id,
            "status": status,
            "executed": executed,
            "terminal": terminal,
            "reason": latest.reason,
        }
        if latest.mode not in ("rejected", "lost_ack_rejected") and now >= latest.power_on_at:
            power = "on"
            stable = now >= latest.stable_at
    return {
        "outlet_id": outlet.outlet_id,
        "power": power,
        "stable": stable,
        "last_command": last_command,
        "command_count": len(outlet.commands),
    }


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@app.post("/pdu/reset")
async def reset() -> dict:
    app.state.outlets = {}
    return {"status": "reset"}


@app.get("/pdu/outlets/{outlet_id}")
async def get_outlet(outlet_id: str) -> dict:
    outlet = _outlet(outlet_id)
    settings = outlet.settings
    if settings.outlet_status_delay_s:
        await asyncio.sleep(settings.outlet_status_delay_s)
    if settings.outlet_status_fail:
        # Simulate an erroring status endpoint (500). The restoration service
        # must keep the peak charge while independently polling the command
        # record route.
        raise HTTPException(
            status_code=500, detail="injected outlet status failure"
        )
    return _outlet_status(outlet, time.monotonic())


@app.get("/pdu/outlets/{outlet_id}/settings")
async def get_settings(outlet_id: str) -> OutletSettings:
    return _outlet(outlet_id).settings


@app.put("/pdu/outlets/{outlet_id}/settings")
async def put_settings(outlet_id: str, settings: OutletSettings) -> OutletSettings:
    _outlet(outlet_id).settings = settings
    return settings


@app.get("/pdu/outlets/{outlet_id}/commands/{command_id}")
async def get_command(outlet_id: str, command_id: str) -> dict:
    outlet = _outlet(outlet_id)
    settings = outlet.settings
    if settings.command_status_delay_s:
        await asyncio.sleep(settings.command_status_delay_s)
    if settings.command_status_fail:
        # Simulate an erroring command endpoint; the outlet status route must
        # still be able to confirm a stable start on its own.
        raise HTTPException(
            status_code=500, detail="injected command status failure"
        )
    for command in outlet.commands:
        if command.command_id == command_id:
            status, executed, terminal = _command_status(command, time.monotonic())
            return {
                "outlet_id": outlet_id,
                "command_id": command_id,
                "status": status,
                "executed": executed,
                "terminal": terminal,
                "reason": command.reason,
            }
    raise HTTPException(status_code=404, detail="command not found")


@app.post("/pdu/outlets/{outlet_id}/power-on")
async def power_on(outlet_id: str, body: PowerOnBody | None = None) -> dict:
    outlet = _outlet(outlet_id)
    settings = outlet.settings
    command_id = (body.command_id if body and body.command_id else str(uuid.uuid4()))
    now = time.monotonic()

    reason = None
    if settings.mode in ("rejected", "lost_ack_rejected"):
        reason = "relay interlock open"

    command = CommandRecord(
        command_id=command_id,
        mode=settings.mode,
        created_at=now,
        power_on_at=now + settings.power_on_delay_s,
        stable_at=now + settings.power_on_delay_s + settings.stable_delay_s,
        ack_delay_s=settings.ack_delay_s,
        reason=reason,
    )
    outlet.commands.append(command)

    if settings.mode in ("rejected", "lost_ack_rejected"):
        # A lost rejection never answers; the API has to discover the terminal
        # outcome by polling the command.
        if settings.mode == "lost_ack_rejected":
            await asyncio.sleep(settings.ack_delay_s or 30.0)
        return {
            "outlet_id": outlet_id,
            "command_id": command_id,
            "accepted": False,
            "executed": False,
            "terminal": True,
            "reason": reason,
        }

    if settings.mode == "lost_ack":
        # Simulate an acknowledgement that never reaches the caller.
        await asyncio.sleep(settings.ack_delay_s or 30.0)
    elif settings.ack_delay_s > 0:
        await asyncio.sleep(settings.ack_delay_s)

    return {
        "outlet_id": outlet_id,
        "command_id": command_id,
        "accepted": True,
        "executed": True,
        "terminal": False,
        "reason": None,
    }
