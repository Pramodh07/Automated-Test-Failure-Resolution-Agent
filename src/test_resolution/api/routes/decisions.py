"""Authenticated human review decisions.

The decision endpoint requires a dedicated human credential and an asserted human
identity. An approval records the reviewer's decision and moves the execution to
``APPROVED``; it never merges or deploys the pull request, and normal branch
protection, CODEOWNERS and required checks remain enforced by the repository.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status

from test_resolution.api.dependencies import (
    get_correlation_id,
    get_human_actor,
    get_human_decision_service,
    require_human_decision_token,
    require_trusted_origin,
)
from test_resolution.api.schemas import DecisionRequest, DecisionResponse
from test_resolution.application.decisions import HumanDecisionService
from test_resolution.domain.errors import (
    ExecutionNotFoundError,
    HumanDecisionDisabledError,
    HumanDecisionIdentityError,
    HumanDecisionStateError,
)

router = APIRouter(
    prefix="/api/v1/executions",
    tags=["human-review"],
    dependencies=[Depends(require_human_decision_token), Depends(require_trusted_origin)],
)


@router.post(
    "/{execution_id}/decision",
    response_model=DecisionResponse,
    summary="Record a human reviewer decision for a pull request",
    responses={
        status.HTTP_401_UNAUTHORIZED: {"description": "Missing human identity or credential"},
        status.HTTP_403_FORBIDDEN: {"description": "Identity rejected or decisions disabled"},
        status.HTTP_404_NOT_FOUND: {"description": "Execution not found"},
        status.HTTP_409_CONFLICT: {"description": "Execution is not awaiting human review"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Human decisions are not configured"},
    },
)
async def record_decision(
    execution_id: UUID,
    payload: DecisionRequest,
    service: Annotated[HumanDecisionService, Depends(get_human_decision_service)],
    actor: Annotated[str, Depends(get_human_actor)],
    correlation_id: Annotated[str, Depends(get_correlation_id)],
) -> DecisionResponse:
    """Only a non-service human identity may approve, reject or close."""

    try:
        execution = await service.decide(
            execution_id,
            actor_id=actor,
            decision=payload.decision,
            rationale=payload.rationale,
            correlation_id=correlation_id,
        )
    except ExecutionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="execution not found",
        ) from exc
    except HumanDecisionDisabledError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="human decisions are disabled by configuration",
        ) from exc
    except HumanDecisionIdentityError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="the presented human identity is not authorized",
        ) from exc
    except HumanDecisionStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return DecisionResponse(
        execution_id=execution.id,
        decision=payload.decision,
        status=execution.status,
        pr_reference=execution.pr_reference,
        updated_at=execution.updated_at,
    )
