"""Health endpoints.

Liveness proves the process is running. Readiness proves the process can reach
its durable dependencies. Neither endpoint reveals hostnames, credentials or
exception details.
"""

from __future__ import annotations

from typing import Annotated, Literal

import structlog
from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel

from test_resolution.adapters.database.engine import Database
from test_resolution.api.dependencies import get_database

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: Literal["alive", "ready", "not_ready"]


@router.get("/health/live", response_model=HealthResponse, summary="Liveness probe")
async def liveness() -> HealthResponse:
    """Return success whenever the process is able to serve requests."""

    return HealthResponse(status="alive")


@router.get(
    "/health/ready",
    response_model=HealthResponse,
    summary="Readiness probe",
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": HealthResponse}},
)
async def readiness(
    response: Response,
    database: Annotated[Database, Depends(get_database)],
) -> HealthResponse:
    """Check durable dependencies without exposing failure details."""

    try:
        await database.ping()
    except Exception as exc:  # readiness must not leak internals
        logger.warning("readiness_check_failed", error_type=type(exc).__name__)
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthResponse(status="not_ready")
    return HealthResponse(status="ready")
