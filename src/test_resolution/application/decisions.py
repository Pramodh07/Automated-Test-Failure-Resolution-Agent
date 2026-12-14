"""Human review decisions.

A human decision is the only way an execution can leave human review. The agent
can never approve its own change, and an approval only records the reviewer's
decision: it does not merge, deploy or bypass branch protection. The wake-up
identity must be a non-service human and the request must present the dedicated
human-decision credential.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

import structlog

from test_resolution.application.workflow import TransitionService
from test_resolution.config.settings import Settings
from test_resolution.domain.audit import AuditEventDraft
from test_resolution.domain.decisions import (
    DECISION_REASON,
    DECISION_STATE,
    HumanDecision,
    validate_actor_id,
)
from test_resolution.domain.enums import ActorType, ExecutionState
from test_resolution.domain.errors import (
    ExecutionNotFoundError,
    HumanDecisionDisabledError,
    HumanDecisionIdentityError,
    HumanDecisionStateError,
)
from test_resolution.domain.hashing import sha256_hex
from test_resolution.domain.redaction import Redactor
from test_resolution.observability import get_metrics
from test_resolution.ports.repository import ExecutionRecord, WorkflowStore

logger = structlog.get_logger(__name__)

_ACTION_DECIDED = "human.decision_recorded"


class HumanDecisionService:
    """Record a reviewer decision and move the execution to its terminal state."""

    def __init__(
        self,
        *,
        store: WorkflowStore,
        settings: Settings,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._settings = settings
        self._clock = clock or (lambda: datetime.now(UTC))
        self._transitions = TransitionService(store=store)
        self._redactor = Redactor(enabled=True)

    async def decide(
        self,
        execution_id: UUID,
        *,
        actor_id: str,
        decision: HumanDecision,
        rationale: str,
        correlation_id: str | None = None,
    ) -> ExecutionRecord:
        if not self._settings.human_decisions_enabled:
            raise HumanDecisionDisabledError("human decisions are disabled by configuration")
        try:
            validate_actor_id(actor_id)
        except ValueError as exc:
            raise HumanDecisionIdentityError(
                "the presented human identity is not authorized"
            ) from exc

        execution = await self._store.get_execution(execution_id)
        if execution is None:
            raise ExecutionNotFoundError
        if execution.status is not ExecutionState.HUMAN_REVIEW:
            raise HumanDecisionStateError(
                f"execution is in '{execution.status.value}', not 'human_review'"
            )

        correlation = correlation_id or execution.correlation_id
        rationale_hash = sha256_hex(rationale)
        target = DECISION_STATE[decision]
        record = await self._transitions.apply(
            execution_id=execution_id,
            new_state=target,
            actor_type=ActorType.HUMAN,
            actor_id=actor_id,
            reason=f"{DECISION_REASON[decision]}; rationale_sha256={rationale_hash}",
            correlation_id=correlation,
            policy_decision_reference=execution.pr_reference,
        )
        await self._store.append_audit(
            AuditEventDraft(
                execution_id=execution_id,
                actor_type=ActorType.HUMAN,
                actor_id=actor_id,
                action=_ACTION_DECIDED,
                decision=decision.value,
                metadata={
                    "rationale_hash": rationale_hash,
                    "rationale": self._redactor.redact_text(rationale).text[:2_000],
                    "pr_reference": execution.pr_reference,
                },
                occurred_at=self._clock(),
            )
        )
        get_metrics().record_pr_acceptance(decision=decision.value)
        if decision is HumanDecision.APPROVE:
            get_metrics().record_root_cause_confirmed(
                category=(
                    execution.failure_category.value
                    if execution.failure_category is not None
                    else "unknown"
                )
            )
        logger.info(
            "human_decision_recorded",
            execution_id=str(execution_id),
            decision=decision.value,
            actor_id=actor_id,
        )
        return record
