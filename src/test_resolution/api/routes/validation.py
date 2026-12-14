"""Authenticated deterministic validation endpoints.

Validation is server-owned: the caller may choose which persisted patch to
validate, but never which commands run or whether a result passes. The endpoints
expose bounded suite metadata only; raw reports remain in object storage.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status

from test_resolution.api.dependencies import (
    get_correlation_id,
    get_validation_service,
    require_api_token,
)
from test_resolution.api.schemas import (
    ValidationRequest,
    ValidationResponse,
    ValidationRunSchema,
)
from test_resolution.application.validation import ValidationOutcome, ValidationService
from test_resolution.domain.errors import (
    ExecutionNotFoundError,
    SandboxCleanupError,
    SandboxError,
    ValidationConfigurationError,
    ValidationDisabledError,
    ValidationIntegrityError,
    ValidationStateError,
)

router = APIRouter(
    prefix="/api/v1/executions",
    tags=["validation"],
    dependencies=[Depends(require_api_token)],
)


def _response(outcome: ValidationOutcome) -> ValidationResponse:
    report = outcome.report
    suites = [
        ValidationRunSchema(
            suite_name=run.suite_name,
            gate=run.gate,
            mandatory=run.mandatory,
            attempt=run.attempt,
            status=run.status,
            exit_code=run.exit_code,
            duration_ms=run.duration_ms,
            output_bytes=run.output_bytes,
            truncated=run.truncated,
            started_at=run.started_at,
            completed_at=run.completed_at,
            report_available=run.report_reference is not None,
        )
        for run in report.runs
    ]
    return ValidationResponse(
        execution_id=report.execution_id,
        patch_id=report.patch_id,
        execution_status=outcome.execution.status,
        validation_status=report.status,
        attempt=report.attempt,
        suites=suites,
        human_review_required=outcome.patch.plan.human_review_required,
    )


@router.post(
    "/{execution_id}/validate",
    response_model=ValidationResponse,
    summary="Run the approved deterministic validation suites for a patch",
    responses={
        status.HTTP_403_FORBIDDEN: {"description": "Validation is disabled"},
        status.HTTP_404_NOT_FOUND: {"description": "Execution not found"},
        status.HTTP_409_CONFLICT: {"description": "State, retry budget or integrity conflict"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "Validation is not configured or the sandbox is unavailable"
        },
    },
)
async def run_validation(
    execution_id: UUID,
    service: Annotated[ValidationService, Depends(get_validation_service)],
    correlation_id: Annotated[str, Depends(get_correlation_id)],
    payload: ValidationRequest | None = None,
) -> ValidationResponse:
    """Execute only reviewed suites; a failing mandatory suite blocks the PR."""

    try:
        outcome = await service.validate(
            execution_id,
            patch_id=payload.patch_id if payload is not None else None,
            actor_id="api-client",
            correlation_id=correlation_id,
        )
    except ExecutionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="execution not found"
        ) from exc
    except ValidationDisabledError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="validation is disabled by configuration",
        ) from exc
    except ValidationConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="the approved validation plan is not configured",
        ) from exc
    except (ValidationStateError, ValidationIntegrityError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SandboxCleanupError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="validation sandbox cleanup could not be verified",
        ) from exc
    except SandboxError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="approved validation sandbox is unavailable",
        ) from exc
    return _response(outcome)


@router.get(
    "/{execution_id}/validation",
    response_model=ValidationResponse,
    summary="Read the latest persisted deterministic validation report",
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "Execution or report not found"},
        status.HTTP_409_CONFLICT: {"description": "No validation report exists"},
    },
)
async def get_validation_report(
    execution_id: UUID,
    service: Annotated[ValidationService, Depends(get_validation_service)],
    patch_id: UUID | None = None,
) -> ValidationResponse:
    """Return suite metadata without exposing report storage references."""

    try:
        outcome = await service.read_report(execution_id, patch_id=patch_id)
    except ExecutionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="execution not found"
        ) from exc
    except ValidationStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return _response(outcome)
