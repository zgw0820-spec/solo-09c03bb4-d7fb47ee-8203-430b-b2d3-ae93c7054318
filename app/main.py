"""FastAPI application for rack branch-circuit power restoration."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse

from .config import Settings
from .models import (
    BranchSummary,
    LimitUpdate,
    OutletProgress,
    PowerOnRequest,
)
from .pdu import PduClient
from .service import (
    BranchLimitNotSet,
    InsufficientCapacity,
    LimitBelowUsage,
    OutletNotFound as ServiceOutletNotFound,
    RestorationService,
)

LIMIT_PATH = "/branch/limit"


def create_app(
    settings: Settings | None = None,
    pdu_client: PduClient | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        service = RestorationService(settings, pdu_client=pdu_client)
        app.state.service = service
        await service.start()
        try:
            yield
        finally:
            await service.stop()

    app = FastAPI(
        title="Branch-circuit Power Restoration API",
        version="0.1.0",
        description=(
            "Sequential outlet power-on inside a branch current limit. Peak "
            "current is reserved from the moment a start command is issued; it "
            "is only reduced to steady current after the PDU confirms stable "
            "output, and only fully released when the PDU confirms terminal "
            "non-execution."
        ),
        lifespan=lifespan,
    )

    def get_service(request: Request) -> RestorationService:
        return request.app.state.service

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok"}

    @app.put(LIMIT_PATH, response_model=BranchSummary)
    async def set_limit(update: LimitUpdate, request: Request) -> BranchSummary:
        """Set (or replace) the branch current limit in amps."""
        service = get_service(request)
        try:
            return await service.set_limit(update.limit_amps)
        except LimitBelowUsage as exc:
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={
                    "detail": "branch limit is below current reserved current",
                    "code": "limit_below_usage",
                    "limit_amps": update.limit_amps,
                    "used_amps": exc.summary.used_amps,
                },
            )

    @app.get("/branch", response_model=BranchSummary)
    async def get_branch(request: Request) -> BranchSummary:
        """Current branch usage / remaining quota and every outlet's progress."""
        service = get_service(request)
        return await service.branch_summary()

    @app.post(
        "/outlets/{outlet_id}/power-on",
        response_model=OutletProgress,
        status_code=status.HTTP_202_ACCEPTED,
        responses={
            200: {
                "description": (
                    "Duplicate request for an outlet that is waiting or already "
                    "powered on; the original progress is returned unchanged."
                ),
                "model": OutletProgress,
            },
            404: {"description": "Unknown outlet progress"},
            409: {"description": "Branch limit missing or capacity refused"},
        },
    )
    async def power_on(
        outlet_id: str, body: PowerOnRequest, request: Request
    ) -> JSONResponse:
        """Request power-on for one outlet.

        Peak current is reserved as soon as the command is issued. If the branch
        has enough remaining quota the outlet starts immediately, even while
        other outlets are waiting for quota or an acknowledgement.
        """
        service = get_service(request)
        try:
            progress, created = await service.submit(outlet_id, body)
        except BranchLimitNotSet:
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={
                    "detail": "branch limit is not set",
                    "code": "branch_limit_not_set",
                },
            )
        except InsufficientCapacity as exc:
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={
                    "detail": "insufficient branch capacity",
                    "code": "insufficient_capacity",
                    "requested_peak_amps": body.peak_amps,
                    "remaining_amps": exc.summary.remaining_amps,
                    "limit_amps": exc.summary.limit_amps,
                    "used_amps": exc.summary.used_amps,
                },
            )
        return JSONResponse(
            status_code=(
                status.HTTP_202_ACCEPTED if created else status.HTTP_200_OK
            ),
            content=progress.model_dump(mode="json"),
        )

    @app.get("/outlets/{outlet_id}", response_model=OutletProgress)
    async def get_outlet(outlet_id: str, request: Request) -> OutletProgress:
        service = get_service(request)
        try:
            return await service.get_outlet(outlet_id)
        except ServiceOutletNotFound:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="no power-on attempt for this outlet",
            )

    @app.get("/outlets", response_model=list[OutletProgress])
    async def list_outlets(request: Request) -> list[OutletProgress]:
        service = get_service(request)
        return await service.list_outlets()

    if os.getenv("ENABLE_ADMIN_RESET", "").lower() in {"1", "true", "yes"}:
        @app.post("/admin/reset", include_in_schema=False)
        async def admin_reset(request: Request) -> dict:
            """Demo helper: clear limit and history. Off unless enabled."""
            await get_service(request).reset()
            return {"status": "reset"}

    return app


app = create_app()
