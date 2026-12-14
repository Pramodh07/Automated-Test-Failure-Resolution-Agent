"""Durable workflow store port.

The application never imports SQLAlchemy models. These value objects are the
only shape it sees, which keeps workflow rules testable without a database.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from test_resolution.domain.audit import AuditEventDraft
from test_resolution.domain.enums import ExecutionState, FailureCategory, JobStage
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.state_machine import Transition

HUMAN_ACTION_STATES = frozenset(
    {
        ExecutionState.NEEDS_HUMAN_REVIEW,
        ExecutionState.HUMAN_REVIEW,
        ExecutionState.CHANGES_REQUESTED,
    }
)


@dataclass(frozen=True, slots=True)
class ExecutionRecord:
    """Read model for one workflow execution."""

    id: UUID
    event_id: UUID
    repository_id: str
    commit_sha: str
    branch: str
    ci_run_id: str
    environment: str
    status: ExecutionState
    failure_category: FailureCategory | None
    confidence: float | None
    attempt_count: int
    correlation_id: str
    pr_reference: str | None
    failure_signature: str | None
    created_at: datetime
    updated_at: datetime
    llm_call_count: int = 0
    llm_cost_usd: float = 0.0
    mcp_call_count: int = 0

    @property
    def human_action_required(self) -> bool:
        return self.status in HUMAN_ACTION_STATES


@dataclass(frozen=True, slots=True)
class CreationResult:
    """Outcome of an idempotent execution insert."""

    execution: ExecutionRecord
    duplicate: bool
    payload_mismatch: bool = False


class WorkflowStore(Protocol):
    """Persistence operations required by ingestion and the worker."""

    async def create_execution(
        self,
        *,
        event: FailureEvent,
        correlation_id: str,
        actor_id: str,
        job_stage: JobStage,
        max_attempts: int,
        trace_context: Mapping[str, str] | None = None,
    ) -> CreationResult:
        """Persist the event, execution, genesis audit and first queue job.

        Must be atomic. A repeated ``event_id`` returns the existing execution
        without creating a second one; a differing payload hash is reported as
        a mismatch instead of being silently deduplicated.
        """
        ...

    async def get_execution(self, execution_id: UUID) -> ExecutionRecord | None: ...

    async def get_failure_event(self, execution_id: UUID) -> FailureEvent | None: ...

    async def apply_transition(self, record: Transition) -> ExecutionRecord:
        """Persist a validated transition and append its audit record atomically.

        Replaying a transition to a state the execution already reached is a
        no-op; a conflicting current state raises ``ConcurrentTransitionError``.
        """
        ...

    async def append_audit(self, draft: AuditEventDraft) -> None:
        """Append a standalone audit record to the execution's chain."""
        ...

    async def set_failure_signature(
        self,
        execution_id: UUID,
        signature: str,
    ) -> ExecutionRecord | None:
        """Persist the stable failure signature, returning the updated record."""
        ...

    async def set_classification(
        self,
        execution_id: UUID,
        *,
        category: FailureCategory,
        confidence: float,
    ) -> ExecutionRecord | None:
        """Persist the root-cause category and confidence for an execution."""
        ...

    async def set_pr_reference(
        self,
        execution_id: UUID,
        *,
        pr_reference: str,
    ) -> ExecutionRecord | None:
        """Persist the provider reference for a created pull request."""
        ...
