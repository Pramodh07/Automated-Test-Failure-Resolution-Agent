"""State transition use case.

Validation stays in the pure domain machine; this service loads current state,
builds the immutable transition record and asks the store to persist it and its
audit event atomically.
"""

from __future__ import annotations

from uuid import UUID

from test_resolution.domain.enums import ActorType, ExecutionState
from test_resolution.domain.errors import ExecutionNotFoundError
from test_resolution.domain.state_machine import is_terminal, transition
from test_resolution.observability import get_metrics
from test_resolution.ports.repository import ExecutionRecord, WorkflowStore


class TransitionService:
    """Apply a legal state change idempotently."""

    def __init__(self, *, store: WorkflowStore) -> None:
        self._store = store

    async def apply(
        self,
        *,
        execution_id: UUID,
        new_state: ExecutionState,
        actor_type: ActorType,
        actor_id: str,
        reason: str,
        correlation_id: str,
        evidence_reference: str | None = None,
        policy_decision_reference: str | None = None,
    ) -> ExecutionRecord:
        current = await self._store.get_execution(execution_id)
        if current is None:
            raise ExecutionNotFoundError
        if current.status is new_state:
            return current

        record = transition(
            execution_id=str(execution_id),
            previous_state=current.status,
            new_state=new_state,
            actor_type=actor_type,
            actor_id=actor_id,
            reason=reason,
            correlation_id=correlation_id,
            evidence_reference=evidence_reference,
            policy_decision_reference=policy_decision_reference,
        )
        updated = await self._store.apply_transition(record)
        if is_terminal(updated.status):
            duration = max(
                (updated.updated_at - updated.created_at).total_seconds(),
                0.0,
            )
            get_metrics().record_execution_outcome(
                outcome=updated.status.value,
                category=(
                    updated.failure_category.value if updated.failure_category else "unknown"
                ),
                duration_seconds=duration,
            )
        return updated
