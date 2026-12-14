"""PostgreSQL implementation of the durable workflow store.

All multi-row writes for one workflow action happen in a single transaction:
the execution, its normalized event, its genesis audit record and its first
queue job are committed together or not at all.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import Table, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from test_resolution.adapters.database.engine import Database
from test_resolution.adapters.database.models import (
    AuditEvent,
    Execution,
    FailureEventRecord,
    QueueJob,
)
from test_resolution.domain.audit import AuditEventDraft, compute_event_hash
from test_resolution.domain.enums import (
    ActorType,
    ExecutionState,
    FailureCategory,
    JobStage,
    JobStatus,
)
from test_resolution.domain.errors import (
    ConcurrentTransitionError,
    ExecutionNotFoundError,
)
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.hashing import hash_payload
from test_resolution.domain.state_machine import Transition
from test_resolution.ports.repository import CreationResult, ExecutionRecord


def _to_record(execution: Execution) -> ExecutionRecord:
    return ExecutionRecord(
        id=execution.id,
        event_id=execution.event_id,
        repository_id=execution.repository_id,
        commit_sha=execution.commit_sha,
        branch=execution.branch,
        ci_run_id=execution.ci_run_id,
        environment=execution.environment,
        status=ExecutionState(execution.status),
        failure_category=(
            FailureCategory(execution.failure_category) if execution.failure_category else None
        ),
        confidence=execution.confidence,
        attempt_count=execution.attempt_count,
        correlation_id=execution.correlation_id,
        pr_reference=execution.pr_reference,
        failure_signature=execution.failure_signature,
        created_at=execution.created_at,
        updated_at=execution.updated_at,
        llm_call_count=execution.llm_call_count,
        llm_cost_usd=execution.llm_cost_usd,
        mcp_call_count=execution.mcp_call_count,
    )


class SqlAlchemyWorkflowStore:
    """Durable store backed by PostgreSQL and the section 7 schema."""

    def __init__(self, database: Database) -> None:
        self._database = database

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
        event_id = UUID(event.event_id)
        payload = event.model_dump(mode="json")
        payload_hash = hash_payload(payload)
        job_payload: dict[str, Any] = {"event_id": str(event_id)}
        if trace_context:
            job_payload.update({str(key): str(value) for key, value in trace_context.items()})
        now = datetime.now(UTC)

        async with self._database.session() as session:
            executions = cast("Table", Execution.__table__)
            execution_id = await session.scalar(
                pg_insert(executions)
                .values(
                    id=uuid.uuid4(),
                    event_id=event_id,
                    repository_id=event.repository,
                    commit_sha=event.commit_sha,
                    branch=event.branch,
                    ci_run_id=event.run_id,
                    environment=event.environment,
                    status=ExecutionState.RECEIVED,
                    attempt_count=0,
                    llm_call_count=0,
                    llm_cost_usd=0.0,
                    mcp_call_count=0,
                    correlation_id=correlation_id,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=[executions.c.event_id])
                .returning(executions.c.id)
            )

            if execution_id is None:
                return await self._existing_result(session, event_id, payload_hash)

            session.add(
                FailureEventRecord(
                    id=uuid.uuid4(),
                    execution_id=execution_id,
                    schema_version=event.schema_version,
                    provider=event.provider.value,
                    payload_json=payload,
                    payload_hash=payload_hash,
                    received_at=now,
                )
            )
            await self._append_audit_in_session(
                session,
                AuditEventDraft(
                    execution_id=execution_id,
                    actor_type=ActorType.SERVICE,
                    actor_id=actor_id,
                    action="execution.received",
                    decision=ExecutionState.RECEIVED.value,
                    metadata={
                        "event_id": str(event_id),
                        "repository": event.repository,
                        "commit_sha": event.commit_sha,
                        "branch": event.branch,
                        "ci_run_id": event.run_id,
                    },
                    occurred_at=now,
                ),
            )
            session.add(
                QueueJob(
                    id=uuid.uuid4(),
                    execution_id=execution_id,
                    stage=job_stage,
                    idempotency_key=f"{execution_id}:{job_stage.value}",
                    payload=job_payload,
                    status=JobStatus.PENDING,
                    attempts=0,
                    max_attempts=max_attempts,
                    available_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.flush()
            execution = await session.get(Execution, execution_id)
            if execution is None:  # pragma: no cover - defensive invariant
                msg = "execution disappeared inside its own transaction"
                raise RuntimeError(msg)
            return CreationResult(execution=_to_record(execution), duplicate=False)

    async def _existing_result(
        self,
        session: AsyncSession,
        event_id: UUID,
        payload_hash: str,
    ) -> CreationResult:
        execution = await session.scalar(select(Execution).where(Execution.event_id == event_id))
        if execution is None:  # pragma: no cover - defensive invariant
            msg = "conflicting execution could not be loaded"
            raise ConcurrentTransitionError(msg)
        stored_hash = await session.scalar(
            select(FailureEventRecord.payload_hash).where(
                FailureEventRecord.execution_id == execution.id
            )
        )
        return CreationResult(
            execution=_to_record(execution),
            duplicate=True,
            payload_mismatch=stored_hash != payload_hash,
        )

    async def get_execution(self, execution_id: UUID) -> ExecutionRecord | None:
        async with self._database.session() as session:
            execution = await session.get(Execution, execution_id)
            return _to_record(execution) if execution is not None else None

    async def get_failure_event(self, execution_id: UUID) -> FailureEvent | None:
        async with self._database.session() as session:
            payload = await session.scalar(
                select(FailureEventRecord.payload_json).where(
                    FailureEventRecord.execution_id == execution_id
                )
            )
        if payload is None:
            return None
        return FailureEvent.model_validate(payload)

    async def apply_transition(self, record: Transition) -> ExecutionRecord:
        execution_id = UUID(record.execution_id)
        async with self._database.session() as session:
            execution = await session.get(Execution, execution_id, with_for_update=True)
            if execution is None:
                raise ExecutionNotFoundError
            if execution.status == record.new_state:
                return _to_record(execution)
            if execution.status != record.previous_state:
                msg = (
                    f"execution is in {execution.status} but transition expected "
                    f"{record.previous_state}"
                )
                raise ConcurrentTransitionError(msg)

            execution.status = record.new_state
            execution.updated_at = record.occurred_at
            await self._append_audit_in_session(
                session,
                AuditEventDraft(
                    execution_id=execution_id,
                    actor_type=record.actor_type,
                    actor_id=record.actor_id,
                    action="execution.state_changed",
                    decision=record.new_state.value,
                    metadata={
                        "previous_state": record.previous_state.value,
                        "reason": record.reason,
                        "correlation_id": record.correlation_id,
                        "evidence_reference": record.evidence_reference,
                        "policy_decision_reference": record.policy_decision_reference,
                    },
                    occurred_at=record.occurred_at,
                ),
            )
            await session.flush()
            return _to_record(execution)

    async def append_audit(self, draft: AuditEventDraft) -> None:
        async with self._database.session() as session:
            await self._append_audit_in_session(session, draft)

    async def set_failure_signature(
        self,
        execution_id: UUID,
        signature: str,
    ) -> ExecutionRecord | None:
        if len(signature) != 64 or any(
            character not in "0123456789abcdef" for character in signature
        ):
            msg = "failure signature must be a lowercase SHA-256 hex digest"
            raise ValueError(msg)
        async with self._database.session() as session:
            execution = await session.get(Execution, execution_id, with_for_update=True)
            if execution is None:
                return None
            execution.failure_signature = signature
            execution.updated_at = datetime.now(UTC)
            await session.flush()
            return _to_record(execution)

    async def set_classification(
        self,
        execution_id: UUID,
        *,
        category: FailureCategory,
        confidence: float,
    ) -> ExecutionRecord | None:
        if not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
            msg = "classification confidence must be between 0 and 1"
            raise ValueError(msg)
        async with self._database.session() as session:
            execution = await session.get(Execution, execution_id, with_for_update=True)
            if execution is None:
                return None
            execution.failure_category = category
            execution.confidence = confidence
            execution.updated_at = datetime.now(UTC)
            await session.flush()
            return _to_record(execution)

    async def set_pr_reference(
        self,
        execution_id: UUID,
        *,
        pr_reference: str,
    ) -> ExecutionRecord | None:
        if not pr_reference.strip() or "\x00" in pr_reference:
            msg = "pull request reference must be a non-empty, NUL-free string"
            raise ValueError(msg)
        async with self._database.session() as session:
            execution = await session.get(Execution, execution_id, with_for_update=True)
            if execution is None:
                return None
            execution.pr_reference = pr_reference
            execution.updated_at = datetime.now(UTC)
            await session.flush()
            return _to_record(execution)

    async def reserve_llm_call(
        self,
        execution_id: UUID,
        *,
        max_calls: int,
        max_cost: float,
    ) -> bool:
        if max_calls < 0 or max_cost < 0:
            msg = "LLM budgets must not be negative"
            raise ValueError(msg)
        conditions = [
            Execution.id == execution_id,
            Execution.llm_call_count < max_calls,
        ]
        if max_cost > 0:
            conditions.append(Execution.llm_cost_usd < max_cost)
        statement = (
            update(Execution)
            .where(*conditions)
            .values(
                llm_call_count=Execution.llm_call_count + 1,
                updated_at=datetime.now(UTC),
            )
            .returning(Execution.id)
        )
        async with self._database.session() as session:
            return await session.scalar(statement) is not None

    async def record_llm_cost(self, execution_id: UUID, cost_usd: float) -> None:
        if not math.isfinite(cost_usd) or cost_usd < 0:
            msg = "LLM cost must be a finite, non-negative number"
            raise ValueError(msg)
        statement = (
            update(Execution)
            .where(Execution.id == execution_id)
            .values(
                llm_cost_usd=Execution.llm_cost_usd + cost_usd,
                updated_at=datetime.now(UTC),
            )
        )
        async with self._database.session() as session:
            await session.execute(statement)

    async def _append_audit_in_session(
        self,
        session: AsyncSession,
        draft: AuditEventDraft,
    ) -> None:
        chain_key = str(draft.execution_id) if draft.execution_id else "audit-global"
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": chain_key},
        )

        previous_stmt = select(AuditEvent.created_at, AuditEvent.event_hash).order_by(
            AuditEvent.created_at.desc()
        )
        if draft.execution_id is not None:
            previous_stmt = previous_stmt.where(AuditEvent.execution_id == draft.execution_id)
        previous = (await session.execute(previous_stmt.limit(1))).first()
        previous_hash = previous.event_hash if previous is not None else None

        # Keep chain ordering strict even when two appends share a timestamp.
        if previous is not None and draft.occurred_at <= previous.created_at:
            draft = draft.model_copy(
                update={"occurred_at": previous.created_at + timedelta(microseconds=1)}
            )

        event_id = uuid.uuid4()
        session.add(
            AuditEvent(
                id=event_id,
                execution_id=draft.execution_id,
                actor_type=draft.actor_type,
                actor_id=draft.actor_id,
                action=draft.action,
                decision=draft.decision,
                metadata_redacted=draft.metadata,
                previous_event_hash=previous_hash,
                event_hash=compute_event_hash(
                    event_id=event_id,
                    previous_event_hash=previous_hash,
                    draft=draft,
                ),
                created_at=draft.occurred_at,
            )
        )
