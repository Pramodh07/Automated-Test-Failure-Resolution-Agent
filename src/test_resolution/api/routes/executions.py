"""Execution status endpoint."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status

from test_resolution.api.dependencies import get_workflow_store, require_api_token
from test_resolution.api.schemas import ExecutionStatusResponse
from test_resolution.ports.repository import WorkflowStore

router = APIRouter(
    prefix="/api/v1/executions",
    tags=["executions"],
    dependencies=[Depends(require_api_token)],
)


@router.get(
    "/{execution_id}",
    response_model=ExecutionStatusResponse,
    summary="Read safe execution status",
    responses={status.HTTP_404_NOT_FOUND: {"description": "Execution not found"}},
)
async def get_execution_status(
    execution_id: UUID,
    store: Annotated[WorkflowStore, Depends(get_workflow_store)],
) -> ExecutionStatusResponse:
    """Return workflow metadata without raw payloads, artifacts or prompts."""

    record = await store.get_execution(execution_id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="execution not found",
        )

    return ExecutionStatusResponse(
        execution_id=record.id,
        event_id=record.event_id,
        status=record.status,
        repository=record.repository_id,
        commit_sha=record.commit_sha,
        branch=record.branch,
        environment=record.environment,
        failure_category=record.failure_category,
        confidence=record.confidence,
        current_stage=record.status.value,
        retry_count=record.attempt_count,
        human_action_required=record.human_action_required,
        pr_reference=record.pr_reference,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )
