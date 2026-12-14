"""Signed CI failure ingestion endpoint."""

from __future__ import annotations

from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status

from test_resolution.api.dependencies import (
    get_app_settings,
    get_correlation_id,
    get_ingestion_service,
)
from test_resolution.api.schemas import IngestionAccepted
from test_resolution.application.ingestion import IngestionService
from test_resolution.config.settings import Settings
from test_resolution.domain.errors import DuplicateEventConflictError, InvalidEventError
from test_resolution.domain.policies import BranchNotAllowedError, RepositoryNotAllowedError
from test_resolution.domain.signature import (
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    WebhookNotConfiguredError,
    WebhookSignatureError,
)

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/ci", tags=["ingestion"])

_MAX_CONTENT_LENGTH_DIGITS = 20


async def _read_limited_body(request: Request, limit: int) -> bytes:
    """Read the raw body while enforcing the configured size ceiling."""

    declared = request.headers.get("content-length")
    if declared is not None:
        if not declared.isdigit() or len(declared) > _MAX_CONTENT_LENGTH_DIGITS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="invalid content length",
            )
        if int(declared) > limit:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="request body too large",
            )

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="request body too large",
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.post(
    "/failures",
    response_model=IngestionAccepted,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Accept a signed CI failure event",
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Invalid request framing"},
        status.HTTP_401_UNAUTHORIZED: {"description": "Signature or timestamp rejected"},
        status.HTTP_403_FORBIDDEN: {"description": "Repository not allowlisted"},
        status.HTTP_409_CONFLICT: {"description": "Event ID reused with different content"},
        status.HTTP_413_CONTENT_TOO_LARGE: {"description": "Payload too large"},
        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE: {"description": "Body must be JSON"},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "Schema validation failed"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Webhook signing not configured"},
    },
)
async def ingest_failure(
    request: Request,
    service: Annotated[IngestionService, Depends(get_ingestion_service)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> IngestionAccepted:
    """Authenticate, validate and enqueue a failure event, then return quickly."""

    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="content type must be application/json",
        )

    body = await _read_limited_body(request, settings.max_webhook_bytes)

    try:
        result = await service.ingest(
            body=body,
            timestamp=request.headers.get(HEADER_TIMESTAMP),
            signature=request.headers.get(HEADER_SIGNATURE),
            correlation_id=get_correlation_id(request),
        )
    except WebhookNotConfiguredError as exc:
        # Fail closed: without a secret no request can be authenticated.
        logger.error("webhook_not_configured")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="webhook authentication is unavailable",
        ) from exc
    except WebhookSignatureError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid webhook authentication",
        ) from exc
    except RepositoryNotAllowedError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="request source is not permitted",
        ) from exc
    except BranchNotAllowedError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="request source is not permitted",
        ) from exc
    except DuplicateEventConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="event id conflicts with existing content",
        ) from exc
    except InvalidEventError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="invalid failure event",
        ) from exc

    return IngestionAccepted(
        execution_id=result.execution_id,
        status=result.status,
        duplicate=result.duplicate,
    )
