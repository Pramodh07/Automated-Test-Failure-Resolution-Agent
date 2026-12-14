"""Authenticated patch-plan submission and sandbox application.

The endpoint is deliberately narrow: it accepts a structured plan and a unified
diff, then lets deterministic policy, secret scanning and the approved sandbox
decide what happens. It never creates a PR, merges or deploys.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import ValidationError

from test_resolution.api.dependencies import (
    get_correlation_id,
    get_patch_service,
    get_workflow_store,
    require_api_token,
)
from test_resolution.api.schemas import PatchResponse, PatchSubmitRequest
from test_resolution.application.patching import PatchService
from test_resolution.domain.errors import (
    ExecutionNotFoundError,
    PatchDisabledError,
    PatchStateError,
    PatchValidationError,
    SandboxCleanupError,
    SandboxError,
)
from test_resolution.domain.patches import PatchPlanProposal
from test_resolution.ports.repository import WorkflowStore

router = APIRouter(
    prefix="/api/v1/executions",
    tags=["patches"],
    dependencies=[Depends(require_api_token)],
)


@router.post(
    "/{execution_id}/patches",
    response_model=PatchResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Plan, policy-check and apply a patch in a disposable sandbox",
    responses={
        status.HTTP_403_FORBIDDEN: {"description": "Patch creation is disabled"},
        status.HTTP_404_NOT_FOUND: {"description": "Execution not found"},
        status.HTTP_409_CONFLICT: {"description": "Execution is not accepting patch work"},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": "Invalid plan or diff"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Sandbox unavailable"},
    },
)
async def submit_patch(
    execution_id: UUID,
    payload: PatchSubmitRequest,
    service: Annotated[PatchService, Depends(get_patch_service)],
    correlation_id: Annotated[str, Depends(get_correlation_id)],
) -> PatchResponse:
    """Apply deterministic policy before any file is copied or written."""

    try:
        proposal = PatchPlanProposal.model_validate(payload.plan.model_dump())
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="patch plan is invalid",
        ) from exc

    try:
        outcome = await service.submit(
            execution_id,
            proposal=proposal,
            diff=payload.diff.encode("utf-8"),
            actor_id="api-client",
            correlation_id=correlation_id,
        )
    except ExecutionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="execution not found",
        ) from exc
    except PatchDisabledError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="patch creation is disabled by configuration",
        ) from exc
    except PatchStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except PatchValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="unified diff is invalid or does not match the base tree",
        ) from exc
    except SandboxCleanupError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="sandbox cleanup could not be verified; the workspace is quarantined",
        ) from exc
    except SandboxError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="approved sandbox is unavailable",
        ) from exc

    patch = outcome.patch
    return PatchResponse(
        patch_id=patch.id,
        execution_id=patch.execution_id,
        status=outcome.execution.status,
        policy_status=patch.policy_status,
        risk_level=patch.risk_level,
        policy_reasons=list(patch.policy_reasons),
        protected_categories=list(patch.protected_categories),
        changed_files=list(patch.changed_files),
        lines_added=patch.lines_added,
        lines_removed=patch.lines_removed,
        diff_hash=patch.diff_hash,
        base_commit_sha=patch.base_commit_sha,
        sandbox_reference=patch.sandbox_reference,
        cleaned_up=patch.cleaned_up_at is not None,
        human_review_required=patch.plan.human_review_required,
    )


@router.get(
    "/{execution_id}/patches",
    response_model=list[PatchResponse],
    summary="List persisted patch metadata for one execution",
)
async def list_patches(
    execution_id: UUID,
    service: Annotated[PatchService, Depends(get_patch_service)],
    store: Annotated[WorkflowStore, Depends(get_workflow_store)],
) -> list[PatchResponse]:
    """Expose patch metadata only; diff content stays in object storage."""

    execution = await store.get_execution(execution_id)
    if execution is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="execution not found",
        )
    patches = await service.list_patches(execution_id)
    return [
        PatchResponse(
            patch_id=patch.id,
            execution_id=patch.execution_id,
            status=execution.status,
            policy_status=patch.policy_status,
            risk_level=patch.risk_level,
            policy_reasons=list(patch.policy_reasons),
            protected_categories=list(patch.protected_categories),
            changed_files=list(patch.changed_files),
            lines_added=patch.lines_added,
            lines_removed=patch.lines_removed,
            diff_hash=patch.diff_hash,
            base_commit_sha=patch.base_commit_sha,
            sandbox_reference=patch.sandbox_reference,
            cleaned_up=patch.cleaned_up_at is not None,
            human_review_required=patch.plan.human_review_required,
        )
        for patch in patches
    ]
