"""Restoration accounting and state machine.

Core safety rule
----------------
A power-on start is charged against the branch limit at ``peak_amps`` from the
moment the command is issued. The charge is only reduced when the PDU gives
positive evidence:

* outlet reported on **and** stable after *this* command -> switch to
  ``steady_amps``;
* the command record looked up by the original command id is terminal and was
  never executed -> release everything.

A lost acknowledgement, an unreachable PDU or an outlet that still reports off
are all ambiguous and keep the full peak charge. The service never guesses.

Two independent evidence routes
-------------------------------
Each transient attempt is reconciled through two independent PDU polls:

1. the outlet status route (``GET /pdu/outlets/{id}``);
2. the command record route (``GET /pdu/outlets/{id}/commands/{command_id}``).

Either route may confirm the outcome on its own. A failing or slow outlet
status call never blocks the command lookup (and vice versa): positive
evidence from either route updates the quota immediately, and as soon as the
remaining quota fits a queued outlet its power-on command is dispatched
without waiting for the other route or for any other outlet's reply.

Per outlet and per query kind there is **at most one in-flight request**: a
slow PDU cannot accumulate duplicate polls, and the same request is simply
retried on the next reconcile pass once the previous one has finished.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from uuid import uuid4

from .config import Settings
from .models import (
    ACTIVE_STATES,
    TRANSIENT_STATES,
    BranchSummary,
    OutletProgress,
    OutletState,
    PowerOnRequest,
)
from .pdu import PduClient

logger = logging.getLogger(__name__)

EPSILON = 1e-9


class BranchLimitNotSet(Exception):
    """A power-on was requested before the branch limit was configured."""


class InsufficientCapacity(Exception):
    """The branch cannot fit the request and the caller asked not to wait."""

    def __init__(self, summary: BranchSummary) -> None:
        super().__init__("insufficient branch capacity")
        self.summary = summary


class LimitBelowUsage(Exception):
    """The new limit would be below the current reserved current."""

    def __init__(self, summary: BranchSummary) -> None:
        super().__init__("branch limit is below current usage")
        self.summary = summary


class OutletNotFound(KeyError):
    """No power-on attempt is known for this outlet."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Attempt:
    outlet_id: str
    attempt_no: int
    seq: int
    peak_amps: float
    steady_amps: float
    wait_for_capacity: bool
    command_id: str
    state: OutletState
    reserved_amps: float
    ack_received: bool
    message: str
    created_at: datetime
    updated_at: datetime
    ack_deadline_at: datetime
    last_checked_at: datetime | None = None
    outlet_power: str | None = None
    outlet_stable: bool | None = None


class RestorationService:
    def __init__(
        self,
        settings: Settings,
        pdu_client: PduClient | None = None,
    ) -> None:
        self.settings = settings
        self._pdu = pdu_client
        self._owns_pdu = pdu_client is None
        self._lock = asyncio.Lock()
        self._limit_amps: float | None = None
        self._attempts: dict[str, list[Attempt]] = {}
        self._seq = 0
        self._task: asyncio.Task | None = None
        # (outlet_id, kind) -> in-flight poll task. Kind is "outlet" or
        # "command"; at most one request of each kind per outlet at a time.
        self._poll_tasks: dict[tuple[str, str], asyncio.Task] = {}

    # ------------------------------------------------------------------ life
    async def start(self) -> None:
        if self._pdu is None:
            self._pdu = PduClient(
                self.settings.pdu_base_url,
                default_timeout_s=self.settings.pdu_http_timeout_s,
            )
        self._task = asyncio.create_task(self._run(), name="restoration-reconciler")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        # Drain background polls before closing the HTTP client underneath.
        await self._drain_polls()
        if self._owns_pdu and self._pdu is not None:
            await self._pdu.aclose()

    async def _drain_polls(self) -> None:
        tasks = list(self._poll_tasks.values())
        self._poll_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @property
    def pdu(self) -> PduClient:
        if self._pdu is None:  # pragma: no cover - guarded by start()
            raise RuntimeError("PDU client is not initialised")
        return self._pdu

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.settings.reconcile_interval_s)
            try:
                await self.reconcile_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # keep the reconciler alive
                logger.exception("reconcile pass failed")
            try:
                await self.promote_waiters()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("waiter promotion pass failed")

    # --------------------------------------------------------------- public
    async def reset(self) -> None:
        """Demo/test helper only; disabled unless explicitly configured."""
        await self._drain_polls()
        async with self._lock:
            self._limit_amps = None
            self._attempts.clear()

    async def set_limit(self, limit_amps: float) -> BranchSummary:
        async with self._lock:
            used = self._used_locked()
            if limit_amps < used - EPSILON:
                # Lowering below what is already reserved would put the branch
                # over its own limit; software cannot un-start a peak that is
                # already drawn. Refuse rather than expose a negative margin.
                raise LimitBelowUsage(self._summary_locked())
            self._limit_amps = limit_amps
        # A raised limit may let queued outlets start immediately.
        await self.promote_waiters()
        async with self._lock:
            return self._summary_locked()

    async def branch_summary(self) -> BranchSummary:
        async with self._lock:
            return self._summary_locked()

    async def get_outlet(self, outlet_id: str) -> OutletProgress:
        async with self._lock:
            attempt = self._current_locked(outlet_id)
            if attempt is None:
                raise OutletNotFound(outlet_id)
            return self._progress_locked(attempt)

    async def list_outlets(self) -> list[OutletProgress]:
        async with self._lock:
            return [
                self._progress_locked(attempt)
                for outlet_id in sorted(self._attempts)
                if (attempt := self._current_locked(outlet_id)) is not None
            ]

    async def submit(
        self, outlet_id: str, request: PowerOnRequest
    ) -> tuple[OutletProgress, bool]:
        """Accept a power-on request.

        Returns ``(progress, created)``. ``created`` is False when the request
        matched an outlet that is still pending or already powered on; in that
        case the original progress is returned unchanged.
        """
        send = False
        async with self._lock:
            current = self._current_locked(outlet_id)
            if current is not None and current.state in ACTIVE_STATES:
                # Duplicate while waiting / starting / awaiting ack / on:
                # return original progress without reserving or commanding.
                return self._progress_locked(current), False

            if self._limit_amps is None:
                raise BranchLimitNotSet

            now = _utcnow()
            self._seq += 1
            attempt = Attempt(
                outlet_id=outlet_id,
                attempt_no=len(self._attempts.get(outlet_id, [])) + 1,
                seq=self._seq,
                peak_amps=request.peak_amps,
                steady_amps=request.steady_amps,
                wait_for_capacity=request.wait_for_capacity,
                command_id=str(uuid4()),
                state=OutletState.WAITING_CAPACITY,
                reserved_amps=0.0,
                ack_received=False,
                message="",
                created_at=now,
                updated_at=now,
                ack_deadline_at=now
                + timedelta(seconds=self.settings.pdu_ack_timeout_s),
            )

            if self._remaining_locked() >= request.peak_amps - EPSILON:
                attempt.state = OutletState.STARTING
                attempt.reserved_amps = request.peak_amps
                attempt.message = (
                    "Power-on command issued; peak current is reserved until "
                    "the PDU reports stable output."
                )
                self._attempts.setdefault(outlet_id, []).append(attempt)
                send = True
            elif request.wait_for_capacity:
                attempt.message = (
                    "Waiting for branch capacity. No quota is reserved until "
                    "the power-on command is actually issued."
                )
                self._attempts.setdefault(outlet_id, []).append(attempt)
            else:
                raise InsufficientCapacity(self._summary_locked())

        if send:
            await self._send_power_on(attempt)

        async with self._lock:
            latest = self._current_locked(outlet_id) or attempt
            return self._progress_locked(latest), True

    # ---------------------------------------------------------------- PDU IO
    async def _send_power_on(self, attempt: Attempt) -> None:
        try:
            payload = await asyncio.wait_for(
                self.pdu.power_on(
                    attempt.outlet_id,
                    attempt.command_id,
                    self.settings.pdu_ack_timeout_s,
                ),
                timeout=self.settings.pdu_ack_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Timeout, connection reset or any in-flight ambiguity: the command
            # may have executed. Keep the peak charge and let reconciliation
            # find positive evidence.
            async with self._lock:
                current = self._current_locked(attempt.outlet_id)
                if current is not attempt or attempt.state not in TRANSIENT_STATES:
                    return
                attempt.state = OutletState.ACK_TIMEOUT
                attempt.ack_received = False
                attempt.reserved_amps = attempt.peak_amps
                attempt.updated_at = _utcnow()
                attempt.message = (
                    "Power-on acknowledgement was not received "
                    f"({type(exc).__name__}). Peak current stays reserved until "
                    "the PDU confirms stable output or terminal non-execution."
                )
            return

        accepted = payload.get("accepted", True)
        executed = payload.get("executed")
        terminal = bool(payload.get("terminal", False))

        if accepted is False and executed is False and terminal:
            async with self._lock:
                current = self._current_locked(attempt.outlet_id)
                if current is not attempt or attempt.state not in TRANSIENT_STATES:
                    return
                reason = payload.get("reason") or "no reason supplied"
                attempt.state = OutletState.RELEASED_NOT_EXECUTED
                attempt.reserved_amps = 0.0
                attempt.ack_received = False
                attempt.updated_at = _utcnow()
                attempt.message = (
                    "PDU confirmed the power-on command was not executed and is "
                    f"terminal ({reason}). All quota released."
                )
            await self.promote_waiters()
            return

        if accepted is False:
            # Rejected but not terminal: the PDU's view is inconsistent or the
            # command may still run. Keep the peak and let reconciliation find
            # positive evidence.
            async with self._lock:
                current = self._current_locked(attempt.outlet_id)
                if current is not attempt or attempt.state not in TRANSIENT_STATES:
                    return
                attempt.ack_received = False
                attempt.reserved_amps = attempt.peak_amps
                attempt.updated_at = _utcnow()
                attempt.message = (
                    "PDU did not accept the power-on command but did not report a "
                    "terminal outcome; peak current stays reserved until the "
                    "result is confirmed."
                )
            return

        async with self._lock:
            current = self._current_locked(attempt.outlet_id)
            if current is not attempt or attempt.state not in TRANSIENT_STATES:
                return
            attempt.ack_received = True
            if attempt.state == OutletState.ACK_TIMEOUT:
                attempt.state = OutletState.STARTING
            attempt.updated_at = _utcnow()
            if attempt.state == OutletState.STARTING:
                attempt.message = (
                    "Power-on acknowledged; peak current stays reserved until "
                    "the PDU reports stable output."
                )

    # ---------------------------------------------------------- reconcile
    async def reconcile_once(self) -> None:
        """Ensure every transient attempt has its two evidence polls running.

        Polls run as independent background tasks. Per ``(outlet, kind)`` at
        most one request is in flight, so a slow endpoint never accumulates
        duplicate calls; a finished poll is simply re-issued on the next pass.
        Evidence from either route is applied the moment it arrives.
        """
        async with self._lock:
            for attempt in self._transient_attempts_locked():
                self._ensure_poll_locked(
                    attempt,
                    "outlet",
                    lambda a=attempt: self._outlet_poll(
                        a.outlet_id, a.command_id
                    ),
                )
                self._ensure_poll_locked(
                    attempt,
                    "command",
                    lambda a=attempt: self._command_poll(
                        a.outlet_id, a.command_id
                    ),
                )

    def _ensure_poll_locked(
        self,
        attempt: Attempt,
        kind: str,
        factory: Callable[[], Coroutine[Any, Any, None]],
    ) -> None:
        key = (attempt.outlet_id, kind)
        existing = self._poll_tasks.get(key)
        if existing is not None and not existing.done():
            # The previous request for this route is still in flight: do not
            # start a duplicate. It will be retried on the next pass.
            return
        task = asyncio.create_task(factory(), name=f"pdu-poll-{kind}-{attempt.outlet_id}")
        self._poll_tasks[key] = task
        task.add_done_callback(
            lambda t, k=key: self._poll_done(k, t)
        )

    def _poll_done(self, key: tuple[str, str], task: asyncio.Task) -> None:
        # Only drop the registry entry when it still points at this task; a
        # newer poll (e.g. after a reset) must not be removed by a stale one.
        if self._poll_tasks.get(key) is task:
            self._poll_tasks.pop(key, None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:  # pragma: no cover - poll bodies swallow errors
            logger.exception("PDU poll %s failed", key, exc_info=exc)

    async def _outlet_poll(self, outlet_id: str, command_id: str) -> None:
        try:
            outlet = await self.pdu.get_outlet(outlet_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The status route is unavailable. This is not evidence of
            # anything: keep the peak charge. The command route keeps polling
            # independently and can still confirm terminal non-execution.
            logger.debug("outlet lookup failed for %s: %s", outlet_id, exc)
            async with self._lock:
                attempt = self._find_attempt_locked(outlet_id, command_id)
                if attempt is None or attempt.state not in TRANSIENT_STATES:
                    return
                attempt.updated_at = _utcnow()
                attempt.last_checked_at = attempt.updated_at
                attempt.message = (
                    "Could not read PDU outlet status; peak current stays "
                    f"reserved ({type(exc).__name__}). The command record is "
                    "still being checked independently."
                )
            return

        freed = False
        async with self._lock:
            freed = self._apply_outlet_observation_locked(
                outlet_id, command_id, outlet
            )
        # A confirmed steady state or terminal non-execution frees quota: give
        # queued outlets their power-on command immediately, without waiting
        # for the other route or any other outlet's reply.
        if freed:
            await self.promote_waiters()

    async def _command_poll(self, outlet_id: str, command_id: str) -> None:
        try:
            command = await self.pdu.get_command(outlet_id, command_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A failing command lookup never blocks the outlet status route;
            # ambiguous, so the peak charge is left untouched.
            logger.debug("command lookup failed for %s: %s", command_id, exc)
            return

        freed = False
        async with self._lock:
            attempt = self._find_attempt_locked(outlet_id, command_id)
            if attempt is None or attempt.state not in TRANSIENT_STATES:
                return
            now = _utcnow()
            attempt.last_checked_at = now
            attempt.updated_at = now
            if self._is_terminal_non_execution(None, command, command_id):
                reason = (command or {}).get("reason")
                attempt.state = OutletState.RELEASED_NOT_EXECUTED
                attempt.reserved_amps = 0.0
                attempt.ack_received = False
                attempt.message = (
                    "PDU command record confirms the power-on command is "
                    "terminal and was not executed"
                    + (f" ({reason})" if reason else "")
                    + ". All quota released."
                )
                freed = True
        if freed:
            await self.promote_waiters()

    def _apply_outlet_observation_locked(
        self, outlet_id: str, command_id: str, outlet: dict | None
    ) -> bool:
        """Apply one outlet-status observation. Returns True if quota dropped."""
        attempt = self._find_attempt_locked(outlet_id, command_id)
        if attempt is None or attempt.state not in TRANSIENT_STATES:
            return False

        now = _utcnow()
        attempt.last_checked_at = now
        attempt.updated_at = now

        if outlet is not None:
            attempt.outlet_power = outlet.get("power")
            attempt.outlet_stable = outlet.get("stable")

        # The outlet's own last-command view can also prove terminal
        # non-execution, even if the command endpoint is unavailable.
        if self._is_terminal_non_execution(outlet, None, command_id):
            reason = ((outlet or {}).get("last_command") or {}).get("reason")
            attempt.state = OutletState.RELEASED_NOT_EXECUTED
            attempt.reserved_amps = 0.0
            attempt.ack_received = False
            attempt.message = (
                "PDU confirmed the power-on command is terminal and was "
                "not executed"
                + (f" ({reason})" if reason else "")
                + ". All quota released."
            )
            return True

        if outlet is not None and outlet.get("power") == "on":
            # Only take credit for a live outlet when the PDU's latest
            # command is ours. If another command changed the outlet,
            # our own command's effect is still ambiguous.
            ours = self._outlet_command_is_ours(outlet, command_id)
            if outlet.get("stable") and ours:
                new_state = OutletState.STABLE
                new_reserved = attempt.steady_amps
                attempt.message = (
                    "Outlet is on and stable. Quota is now counted at the "
                    "steady-state current."
                )
            else:
                new_state = (
                    OutletState.STARTING
                    if attempt.ack_received
                    else OutletState.ACK_TIMEOUT
                )
                new_reserved = attempt.peak_amps
                if not ours:
                    attempt.message = (
                        "PDU reports the outlet live but the latest "
                        "command is not ours; peak current remains "
                        "reserved because our command's effect is unclear."
                    )
                else:
                    attempt.message = (
                        "PDU reports the outlet live but not yet stable; "
                        "peak current remains reserved."
                    )
            freed = new_reserved < attempt.reserved_amps
            attempt.state = new_state
            attempt.reserved_amps = new_reserved
            return freed

        # Outlet is off (or unknown): still ambiguous. Hold the peak.
        attempt.reserved_amps = attempt.peak_amps
        if not attempt.ack_received:
            if now < attempt.ack_deadline_at:
                # The in-flight call may still acknowledge.
                attempt.state = OutletState.STARTING
                attempt.message = (
                    "Power-on command issued; waiting for the PDU "
                    "acknowledgement. Peak current is reserved."
                )
            else:
                attempt.state = OutletState.ACK_TIMEOUT
                attempt.message = (
                    "Power-on acknowledgement is missing and the outlet "
                    "still reports off. Peak current stays reserved "
                    "because the command may still execute."
                )
        else:
            attempt.state = OutletState.STARTING
            attempt.message = (
                "PDU acknowledges the command but the outlet still reports "
                "off. Peak current stays reserved while it starts."
            )
        return False

    async def promote_waiters(self) -> None:
        to_send: list[Attempt] = []
        async with self._lock:
            if self._limit_amps is None:
                return
            waiting = sorted(
                (
                    attempt
                    for attempt in self._current_attempts_locked()
                    if attempt.state == OutletState.WAITING_CAPACITY
                ),
                key=lambda attempt: (attempt.created_at, attempt.seq),
            )
            for attempt in waiting:
                if self._remaining_locked() < attempt.peak_amps - EPSILON:
                    continue
                attempt.state = OutletState.STARTING
                attempt.reserved_amps = attempt.peak_amps
                attempt.updated_at = _utcnow()
                attempt.ack_deadline_at = attempt.updated_at + timedelta(
                    seconds=self.settings.pdu_ack_timeout_s
                )
                attempt.ack_received = False
                attempt.message = (
                    "Branch capacity is now available; power-on command issued "
                    "and peak current reserved."
                )
                to_send.append(attempt)

        # Already reserved under the lock; dispatch concurrently so one slow
        # acknowledgement does not delay the other promoted outlets.
        if to_send:
            await asyncio.gather(*(self._send_power_on(a) for a in to_send))

    # ------------------------------------------------------------- helpers
    def _current_locked(self, outlet_id: str) -> Attempt | None:
        attempts = self._attempts.get(outlet_id)
        return attempts[-1] if attempts else None

    def _find_attempt_locked(
        self, outlet_id: str, command_id: str
    ) -> Attempt | None:
        for attempt in self._attempts.get(outlet_id, ()):
            if attempt.command_id == command_id:
                return attempt
        return None

    def _current_attempts_locked(self) -> list[Attempt]:
        return [
            attempt
            for outlet_id in self._attempts
            if (attempt := self._current_locked(outlet_id)) is not None
        ]

    def _transient_attempts_locked(self) -> list[Attempt]:
        return [
            attempt
            for attempt in self._current_attempts_locked()
            if attempt.state in TRANSIENT_STATES
        ]

    def _used_locked(self) -> float:
        return sum(
            attempt.reserved_amps
            for attempt in self._current_attempts_locked()
            if attempt.state in ACTIVE_STATES
        )

    def _remaining_locked(self) -> float:
        assert self._limit_amps is not None
        return self._limit_amps - self._used_locked()

    def _summary_locked(self) -> BranchSummary:
        used = self._used_locked()
        peak = sum(
            attempt.reserved_amps
            for attempt in self._transient_attempts_locked()
        )
        steady = sum(
            attempt.reserved_amps
            for attempt in self._current_attempts_locked()
            if attempt.state == OutletState.STABLE
        )
        waiting = sorted(
            (
                attempt
                for attempt in self._current_attempts_locked()
                if attempt.state == OutletState.WAITING_CAPACITY
            ),
            key=lambda attempt: (attempt.created_at, attempt.seq),
        )
        outlets = [
            self._progress_locked(attempt)
            for outlet_id in sorted(self._attempts)
            if (attempt := self._current_locked(outlet_id)) is not None
        ]
        return BranchSummary(
            limit_amps=self._limit_amps,
            used_amps=round(used, 6),
            remaining_amps=(
                None
                if self._limit_amps is None
                else round(self._limit_amps - used, 6)
            ),
            peak_reserved_amps=round(peak, 6),
            steady_reserved_amps=round(steady, 6),
            waiting_outlets=[attempt.outlet_id for attempt in waiting],
            outlets=outlets,
        )

    def _progress_locked(self, attempt: Attempt) -> OutletProgress:
        return OutletProgress(
            outlet_id=attempt.outlet_id,
            state=attempt.state,
            attempt=attempt.attempt_no,
            command_id=attempt.command_id,
            peak_amps=attempt.peak_amps,
            steady_amps=attempt.steady_amps,
            reserved_amps=round(attempt.reserved_amps, 6),
            ack_received=attempt.ack_received,
            outlet_power=attempt.outlet_power,
            outlet_stable=attempt.outlet_stable,
            message=attempt.message,
            created_at=attempt.created_at,
            updated_at=attempt.updated_at,
            last_checked_at=attempt.last_checked_at,
        )

    @staticmethod
    def _outlet_command_is_ours(outlet: dict, command_id: str) -> bool:
        last = outlet.get("last_command") or {}
        return last.get("command_id") in (None, command_id)

    @staticmethod
    def _is_terminal_non_execution(
        outlet: dict | None,
        command: dict | None,
        command_id: str,
    ) -> bool:
        candidate = command
        if candidate is None and outlet is not None:
            last = outlet.get("last_command") or {}
            if last.get("command_id") == command_id:
                candidate = last
        if not candidate:
            return False
        if candidate.get("command_id") not in (None, command_id):
            return False
        return bool(candidate.get("terminal")) and candidate.get("executed") is False
