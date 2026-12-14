"""Authenticated pull-request creation and read endpoints.

The agent opens a pull request only after deterministic validation passes. It
never merges, deploys or changes branch protection, and a stable head branch
prevents duplicate pull requests across retries.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status

from test_resolution.api.dependencies import (
    get_correlation_id,
    get_patch_service,
    get_pull_request_service,
    get_workflow_store,
    require_api_token,
)
from test_resolution.api.schemas import PullRequestResponse
from test_resolution.application.patching import PatchService
from test_resolution.application.pull_requests import PullRequestOutcome, PullRequestService
from test_resolution.domain.enums import ValidationStatus
from test_resolution.domain.errors import (
    ExecutionNotFoundError,
    FailureEventMissingError,
    PullRequestDisabledError,
    PullRequestProviderError,
    PullRequestStateError,
    PullRequestValidationError,
)
from test_resolution.ports.repository import WorkflowStore

router = APIRouter(
    prefix="/api/v1/executions",
    tags=["pull-requests"],
    dependencies=[Depends(require_api_token)],
)


def _response(outcome: PullRequestOutcome) -> PullRequestResponse:
    record = outcome.pull_request
    return PullRequestResponse(
        pull_request_id=record.id,
        execution_id=record.execution_id,
        patch_id=record.patch_id,
        provider=record.provider,
        repository=record.repository,
        base_branch=record.base_branch,
        head_branch=record.head_branch,
        number=record.number,
        url=record.url,
        title=record.title,
        status=record.status,
        body_hash=record.body_hash,
        validation_status=outcome.patch.validation_status,
        created_at=record.created_at,
    )


@router.post(
    "/{execution_id}/pull-request",
    response_model=PullRequestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an open pull request for a validated patch",
    responses={
        status.HTTP_403_FORBIDDEN: {"description": "Pull request creation is disabled"},
        status.HTTP_404_NOT_FOUND: {"description": "Execution not found"},
        status.HTTP_409_CONFLICT: {
            "description": "Not validated, wrong state or validation did not pass"
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Source-control provider failed"},
    },
)
async def create_pull_request(
    execution_id: UUID,
    service: Annotated[PullRequestService, Depends(get_pull_request_service)],
    correlation_id: Annotated[str, Depends(get_correlation_id)],
    patch_id: UUID | None = None,
) -> PullRequestResponse:
    """Idempotently create or reuse the single PR for this execution branch."""

    try:
        outcome = await service.create(
            execution_id,
            patch_id=patch_id,
            actor_id="api-client",
            correlation_id=correlation_id,
        )
    except ExecutionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="execution not found"
        ) from exc
    except FailureEventMissingError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="the stored failure event is missing",
        ) from exc
    except PullRequestDisabledError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="pull request creation is disabled by configuration",
        ) from exc
    except (PullRequestStateError, PullRequestValidationError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except PullRequestProviderError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="the approved source-control provider failed",
        ) from exc
    return _response(outcome)


@router.get(
    "/{execution_id}/pull-request",
    response_model=list[PullRequestResponse],
    summary="List pull requests created for one execution",
    responses={status.HTTP_404_NOT_FOUND: {"description": "Execution not found"}},
)
async def list_pull_requests(
    execution_id: UUID,
    service: Annotated[PullRequestService, Depends(get_pull_request_service)],
    patches: Annotated[PatchService, Depends(get_patch_service)],
    store: Annotated[WorkflowStore, Depends(get_workflow_store)],
) -> list[PullRequestResponse]:
    """Return bounded pull-request metadata; the body is visible only at the provider."""

    if await store.get_execution(execution_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="execution not found",
        )
    validation_by_patch = {
        patch.id: patch.validation_status for patch in await patches.list_patches(execution_id)
    }
    records = await service.list_for_execution(execution_id)
    return [
        PullRequestResponse(
            pull_request_id=record.id,
            execution_id=record.execution_id,
            patch_id=record.patch_id,
            provider=record.provider,
            repository=record.repository,
            base_branch=record.base_branch,
            head_branch=record.head_branch,
            number=record.number,
            url=record.url,
            title=record.title,
            status=record.status,
            body_hash=record.body_hash,
            validation_status=validation_by_patch.get(
                record.patch_id,
                ValidationStatus.PENDING,
            ),
            created_at=record.created_at,
        )
        for record in records
    ]
