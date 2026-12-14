"""Authorized, redacted evidence retrieval endpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Response, status

from test_resolution.api.dependencies import (
    get_artifact_store,
    get_evidence_store,
    get_workflow_store,
    require_evidence_token,
)
from test_resolution.api.schemas import EvidenceListResponse, EvidenceMetadata
from test_resolution.domain.enums import RedactionStatus
from test_resolution.domain.evidence import content_hash, is_text_kind
from test_resolution.ports.artifacts import ArtifactStore
from test_resolution.ports.evidence import EvidenceRecord, EvidenceStore
from test_resolution.ports.repository import WorkflowStore

logger = structlog.get_logger(__name__)

router = APIRouter(
    prefix="/api/v1/executions",
    tags=["evidence"],
    dependencies=[Depends(require_evidence_token)],
)

_SAFE_REDACTION_STATES = frozenset({RedactionStatus.REDACTED, RedactionStatus.NOT_REQUIRED})


def _is_expired(record: EvidenceRecord, now: datetime) -> bool:
    return record.expires_at is not None and record.expires_at <= now


def _to_metadata(record: EvidenceRecord, *, now: datetime) -> EvidenceMetadata:
    available = (
        is_text_kind(record.kind)
        and not _is_expired(record, now)
        and record.redaction_status in _SAFE_REDACTION_STATES
    )
    return EvidenceMetadata(
        evidence_id=record.id,
        kind=record.kind,
        source=record.source,
        content_hash=record.content_hash,
        size_bytes=record.size_bytes,
        mime_type=record.mime_type,
        redaction_status=record.redaction_status,
        classification=record.classification,
        created_at=record.created_at,
        expires_at=record.expires_at,
        content_available=available,
    )


@router.get(
    "/{execution_id}/evidence",
    response_model=EvidenceListResponse,
    summary="List redacted evidence metadata",
    responses={status.HTTP_404_NOT_FOUND: {"description": "Execution not found"}},
)
async def list_evidence(
    execution_id: UUID,
    store: Annotated[WorkflowStore, Depends(get_workflow_store)],
    evidence_store: Annotated[EvidenceStore, Depends(get_evidence_store)],
) -> EvidenceListResponse:
    """Return evidence inventory without storage keys or raw content."""

    if await store.get_execution(execution_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="execution not found",
        )

    now = datetime.now(UTC)
    records = await evidence_store.list_for_execution(execution_id)
    return EvidenceListResponse(
        execution_id=execution_id,
        items=[_to_metadata(record, now=now) for record in records],
    )


@router.get(
    "/{execution_id}/evidence/{evidence_id}/content",
    summary="Read redacted text evidence",
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "Execution or evidence not found"},
        status.HTTP_410_GONE: {"description": "Evidence retention period has ended"},
        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE: {
            "description": "Binary evidence is not downloadable"
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Evidence integrity check failed"},
    },
)
async def get_evidence_content(
    execution_id: UUID,
    evidence_id: UUID,
    store: Annotated[WorkflowStore, Depends(get_workflow_store)],
    evidence_store: Annotated[EvidenceStore, Depends(get_evidence_store)],
    artifact_store: Annotated[ArtifactStore, Depends(get_artifact_store)],
) -> Response:
    """Serve only redacted text evidence after an integrity check.

    Binary artifacts (traces, screenshots) intentionally have no download path
    in this phase; approved short-lived artifact links arrive with the artifact
    gateway in a later phase.
    """

    if await store.get_execution(execution_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="execution not found",
        )

    record = await evidence_store.get(execution_id, evidence_id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="evidence not found",
        )

    now = datetime.now(UTC)
    if _is_expired(record, now):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="evidence retention period has ended",
        )
    if not is_text_kind(record.kind):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="binary evidence is not available through this endpoint",
        )
    if record.redaction_status not in _SAFE_REDACTION_STATES:
        logger.error(
            "unsafe_evidence_retrieval_blocked",
            execution_id=str(execution_id),
            evidence_id=str(evidence_id),
            redaction_status=record.redaction_status.value,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="evidence is not available for retrieval",
        )

    data = await artifact_store.get(record.storage_key)
    if data is None or content_hash(data) != record.content_hash:
        logger.error(
            "evidence_integrity_check_failed",
            execution_id=str(execution_id),
            evidence_id=str(evidence_id),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="evidence integrity check failed",
        )

    return Response(
        content=data,
        media_type=record.mime_type,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )
