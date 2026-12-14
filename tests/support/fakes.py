"""In-memory ports used by unit and HTTP tests.

These fakes mirror the observable contract of the PostgreSQL adapters without
pretending to reproduce database concurrency. The Postgres integration suite
covers locking, leases and the append-only trigger against a real server.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from test_resolution.domain.audit import AuditEventDraft
from test_resolution.domain.enums import (
    ActorType,
    ExecutionState,
    FailureCategory,
    JobStage,
    JobStatus,
    ValidationStatus,
)
from test_resolution.domain.errors import (
    ArtifactNotFoundError,
    ArtifactTooLargeError,
    ConcurrentTransitionError,
    EmptyArtifactError,
    ExecutionNotFoundError,
)
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.evidence import validate_artifact_reference
from test_resolution.domain.hashing import hash_payload
from test_resolution.domain.signature import (
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    compute_signature,
)
from test_resolution.domain.state_machine import Transition
from test_resolution.domain.validation import ValidationSuite
from test_resolution.ports.artifacts import ArtifactPayload, ArtifactSource, ArtifactStore
from test_resolution.ports.evidence import EvidenceRecord, EvidenceStore
from test_resolution.ports.mcp import ToolInvocationRecord, ToolInvocationStore
from test_resolution.ports.patches import PatchRecord, PatchStore
from test_resolution.ports.pull_requests import PullRequestRecord, PullRequestStore
from test_resolution.ports.queue import FailureOutcome, JobQueue, QueueJob
from test_resolution.ports.repository import CreationResult, ExecutionRecord, WorkflowStore
from test_resolution.ports.sandbox import SandboxHandle
from test_resolution.ports.validation import SuiteOutcome, ValidationRunRecord, ValidationRunStore


def utcnow() -> datetime:
    return datetime.now(UTC)


class InMemoryWorkflowStore(WorkflowStore, ToolInvocationStore):
    """Deterministic store for service and worker tests."""

    def __init__(self) -> None:
        self.executions: dict[UUID, ExecutionRecord] = {}
        self.failure_events: dict[UUID, FailureEvent] = {}
        self.payload_hashes: dict[UUID, str] = {}
        self.event_index: dict[UUID, UUID] = {}
        self.audits: list[AuditEventDraft] = []
        self.failure_signatures: dict[UUID, str] = {}
        self.tool_invocations: list[ToolInvocationRecord] = []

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
        del job_stage, max_attempts, trace_context  # enqueueing is the queue fake's concern
        event_id = UUID(event.event_id)
        payload_hash = hash_payload(event.model_dump(mode="json"))

        existing_id = self.event_index.get(event_id)
        if existing_id is not None:
            return CreationResult(
                execution=self.executions[existing_id],
                duplicate=True,
                payload_mismatch=self.payload_hashes[event_id] != payload_hash,
            )

        now = utcnow()
        execution = ExecutionRecord(
            id=uuid.uuid4(),
            event_id=event_id,
            repository_id=event.repository,
            commit_sha=event.commit_sha,
            branch=event.branch,
            ci_run_id=event.run_id,
            environment=event.environment,
            status=ExecutionState.RECEIVED,
            failure_category=None,
            confidence=None,
            attempt_count=0,
            correlation_id=correlation_id,
            pr_reference=None,
            failure_signature=None,
            created_at=now,
            updated_at=now,
            llm_call_count=0,
            llm_cost_usd=0.0,
            mcp_call_count=0,
        )
        self.executions[execution.id] = execution
        self.failure_events[execution.id] = event
        self.payload_hashes[event_id] = payload_hash
        self.event_index[event_id] = execution.id
        self.audits.append(
            AuditEventDraft(
                execution_id=execution.id,
                actor_type=ActorType.SERVICE,
                actor_id=actor_id,
                action="execution.received",
                decision=ExecutionState.RECEIVED.value,
                metadata={"event_id": str(event_id), "repository": event.repository},
                occurred_at=now,
            )
        )
        return CreationResult(execution=execution, duplicate=False)

    async def get_execution(self, execution_id: UUID) -> ExecutionRecord | None:
        return self.executions.get(execution_id)

    async def get_failure_event(self, execution_id: UUID) -> FailureEvent | None:
        return self.failure_events.get(execution_id)

    async def apply_transition(self, record: Transition) -> ExecutionRecord:
        execution_id = UUID(record.execution_id)
        current = self.executions.get(execution_id)
        if current is None:
            raise ExecutionNotFoundError
        if current.status is record.new_state:
            return current
        if current.status is not record.previous_state:
            msg = (
                f"execution is in {current.status} but transition expected {record.previous_state}"
            )
            raise ConcurrentTransitionError(msg)

        updated = replace(current, status=record.new_state, updated_at=record.occurred_at)
        self.executions[execution_id] = updated
        self.audits.append(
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
                },
                occurred_at=record.occurred_at,
            )
        )
        return updated

    async def append_audit(self, draft: AuditEventDraft) -> None:
        self.audits.append(draft)

    async def set_failure_signature(
        self,
        execution_id: UUID,
        signature: str,
    ) -> ExecutionRecord | None:
        current = self.executions.get(execution_id)
        if current is None:
            return None
        updated = replace(current, failure_signature=signature, updated_at=utcnow())
        self.executions[execution_id] = updated
        self.failure_signatures[execution_id] = signature
        return updated

    async def set_classification(
        self,
        execution_id: UUID,
        *,
        category: FailureCategory,
        confidence: float,
    ) -> ExecutionRecord | None:
        current = self.executions.get(execution_id)
        if current is None:
            return None
        updated = replace(
            current,
            failure_category=category,
            confidence=confidence,
            updated_at=utcnow(),
        )
        self.executions[execution_id] = updated
        return updated

    async def set_pr_reference(
        self,
        execution_id: UUID,
        *,
        pr_reference: str,
    ) -> ExecutionRecord | None:
        current = self.executions.get(execution_id)
        if current is None:
            return None
        updated = replace(current, pr_reference=pr_reference, updated_at=utcnow())
        self.executions[execution_id] = updated
        return updated

    async def reserve_llm_call(
        self,
        execution_id: UUID,
        *,
        max_calls: int,
        max_cost: float,
    ) -> bool:
        current = self.executions.get(execution_id)
        if current is None:
            return False
        if current.llm_call_count >= max_calls:
            return False
        if max_cost > 0 and current.llm_cost_usd >= max_cost:
            return False
        self.executions[execution_id] = replace(
            current,
            llm_call_count=current.llm_call_count + 1,
            updated_at=utcnow(),
        )
        return True

    async def record_llm_cost(self, execution_id: UUID, cost_usd: float) -> None:
        current = self.executions.get(execution_id)
        if current is None:
            return
        self.executions[execution_id] = replace(
            current,
            llm_cost_usd=current.llm_cost_usd + cost_usd,
            updated_at=utcnow(),
        )

    async def reserve_mcp_call(self, execution_id: UUID, *, max_calls: int) -> bool:
        if max_calls < 0:
            msg = "MCP call budgets must not be negative"
            raise ValueError(msg)
        current = self.executions.get(execution_id)
        if current is None:
            return False
        if current.mcp_call_count >= max_calls:
            return False
        self.executions[execution_id] = replace(
            current,
            mcp_call_count=current.mcp_call_count + 1,
            updated_at=utcnow(),
        )
        return True

    async def record_invocation(self, record: ToolInvocationRecord) -> None:
        self.tool_invocations.append(record)

    def audit_actions(self, execution_id: UUID) -> list[str]:
        return [draft.action for draft in self.audits if draft.execution_id == execution_id]

    def audit_events(self, execution_id: UUID) -> list[AuditEventDraft]:
        return [draft for draft in self.audits if draft.execution_id == execution_id]

    def transitions(self, execution_id: UUID) -> list[str]:
        return [
            draft.decision or ""
            for draft in self.audits
            if draft.execution_id == execution_id and draft.action == "execution.state_changed"
        ]


@dataclass(slots=True)
class _StoredJob:
    id: UUID
    execution_id: UUID
    stage: JobStage
    idempotency_key: str
    max_attempts: int
    payload: dict[str, Any]
    status: JobStatus = JobStatus.PENDING
    attempts: int = 0
    available_at: datetime = field(default_factory=utcnow)
    lease_expires_at: datetime | None = None
    last_error: str | None = None
    created_at: datetime = field(default_factory=utcnow)


class InMemoryJobQueue(JobQueue):
    """Queue fake with the same claim/fail/dead-letter semantics as Postgres."""

    def __init__(self) -> None:
        self.jobs: dict[UUID, _StoredJob] = {}

    def enqueue(
        self,
        execution_id: UUID,
        stage: JobStage = JobStage.VALIDATE_EVENT,
        *,
        max_attempts: int = 3,
        payload: dict[str, Any] | None = None,
    ) -> UUID:
        job = _StoredJob(
            id=uuid.uuid4(),
            execution_id=execution_id,
            stage=stage,
            idempotency_key=f"{execution_id}:{stage.value}",
            max_attempts=max_attempts,
            payload=payload or {},
        )
        self.jobs[job.id] = job
        return job.id

    async def schedule(
        self,
        *,
        execution_id: UUID,
        stage: JobStage,
        idempotency_key: str,
        payload: Mapping[str, Any],
        max_attempts: int,
    ) -> bool:
        if any(job.idempotency_key == idempotency_key for job in self.jobs.values()):
            return False
        job = _StoredJob(
            id=uuid.uuid4(),
            execution_id=execution_id,
            stage=stage,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            payload=dict(payload),
        )
        self.jobs[job.id] = job
        return True

    async def claim(self, *, batch_size: int, lease_seconds: int) -> list[QueueJob]:
        now = utcnow()
        claimable = [
            job
            for job in self.jobs.values()
            if (
                (job.status is JobStatus.PENDING and job.available_at <= now)
                or (
                    job.status is JobStatus.IN_PROGRESS
                    and job.lease_expires_at is not None
                    and job.lease_expires_at < now
                )
            )
        ]
        claimable.sort(key=lambda job: (job.available_at, job.created_at))
        claimed: list[QueueJob] = []
        for job in claimable[:batch_size]:
            job.status = JobStatus.IN_PROGRESS
            job.attempts += 1
            job.lease_expires_at = now + timedelta(seconds=lease_seconds)
            claimed.append(
                QueueJob(
                    id=job.id,
                    execution_id=job.execution_id,
                    stage=job.stage,
                    idempotency_key=job.idempotency_key,
                    attempts=job.attempts,
                    max_attempts=job.max_attempts,
                    payload=job.payload,
                )
            )
        return claimed

    async def complete(self, job: QueueJob) -> None:
        stored = self.jobs.get(job.id)
        if (
            stored is not None
            and stored.status is JobStatus.IN_PROGRESS
            and stored.attempts == job.attempts
        ):
            stored.status = JobStatus.COMPLETED
            stored.lease_expires_at = None

    async def fail(
        self,
        job: QueueJob,
        *,
        error: str,
        base_delay_seconds: float,
    ) -> FailureOutcome:
        stored = self.jobs[job.id]
        if stored.status is not JobStatus.IN_PROGRESS or stored.attempts != job.attempts:
            return FailureOutcome(applied=False, dead_lettered=False, available_at=None)

        stored.last_error = error
        stored.lease_expires_at = None
        if job.attempts >= job.max_attempts:
            stored.status = JobStatus.DEAD_LETTER
            return FailureOutcome(applied=True, dead_lettered=True, available_at=None)

        stored.status = JobStatus.PENDING
        stored.available_at = utcnow() + timedelta(
            seconds=min(base_delay_seconds * (2 ** max(job.attempts - 1, 0)), 3_600.0)
        )
        return FailureOutcome(
            applied=True,
            dead_lettered=False,
            available_at=stored.available_at,
        )

    async def depth(self) -> int:
        return sum(
            1
            for job in self.jobs.values()
            if job.status in {JobStatus.PENDING, JobStatus.IN_PROGRESS}
        )

    def status_of(self, job_id: UUID) -> JobStatus:
        return self.jobs[job_id].status

    def make_available(self, job_id: UUID) -> None:
        self.jobs[job_id].available_at = utcnow() - timedelta(seconds=1)

    def expire_lease(self, job_id: UUID) -> None:
        self.jobs[job_id].lease_expires_at = utcnow() - timedelta(seconds=1)


class InMemoryArtifactStore(ArtifactStore):
    """Content-addressed object store used by evidence tests."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.content_types: dict[str, str] = {}

    async def put(self, key: str, data: bytes, *, content_type: str) -> None:
        if not data:
            msg = "refusing to store an empty artifact"
            raise EmptyArtifactError(msg)
        self.objects[key] = data
        self.content_types[key] = content_type

    async def get(self, key: str) -> bytes | None:
        return self.objects.get(key)

    async def delete(self, key: str) -> None:
        self.objects.pop(key, None)
        self.content_types.pop(key, None)

    async def exists(self, key: str) -> bool:
        return key in self.objects


class InMemoryPatchStore(PatchStore):
    """Deterministic patch metadata store for service and API tests."""

    def __init__(self) -> None:
        self.patches: dict[UUID, PatchRecord] = {}

    async def add(self, record: PatchRecord) -> PatchRecord:
        self.patches[record.id] = record
        return record

    async def get(self, execution_id: UUID, patch_id: UUID) -> PatchRecord | None:
        record = self.patches.get(patch_id)
        if record is None or record.execution_id != execution_id:
            return None
        return record

    async def list_for_execution(self, execution_id: UUID) -> list[PatchRecord]:
        return sorted(
            (record for record in self.patches.values() if record.execution_id == execution_id),
            key=lambda record: (record.created_at, str(record.id)),
        )

    async def mark_applied(
        self,
        execution_id: UUID,
        patch_id: UUID,
        *,
        sandbox_reference: str,
        base_tree_hash: str,
        applied_at: datetime,
    ) -> PatchRecord | None:
        record = await self.get(execution_id, patch_id)
        if record is None:
            return None
        updated = replace(
            record,
            sandbox_reference=sandbox_reference,
            base_tree_hash=base_tree_hash,
            applied_at=applied_at,
        )
        self.patches[patch_id] = updated
        return updated

    async def mark_cleaned(
        self,
        execution_id: UUID,
        patch_id: UUID,
        *,
        cleaned_up_at: datetime,
    ) -> PatchRecord | None:
        record = await self.get(execution_id, patch_id)
        if record is None:
            return None
        updated = replace(record, cleaned_up_at=cleaned_up_at)
        self.patches[patch_id] = updated
        return updated

    async def set_validation_status(
        self,
        execution_id: UUID,
        patch_id: UUID,
        *,
        status: ValidationStatus,
    ) -> PatchRecord | None:
        record = await self.get(execution_id, patch_id)
        if record is None:
            return None
        updated = replace(record, validation_status=status)
        self.patches[patch_id] = updated
        return updated


class InMemoryValidationRunStore(ValidationRunStore):
    """Deterministic validation metadata store for unit and API tests."""

    def __init__(self) -> None:
        self.runs: list[ValidationRunRecord] = []

    async def add(self, record: ValidationRunRecord) -> ValidationRunRecord:
        self.runs.append(record)
        return record

    async def list_for_patch(
        self,
        execution_id: UUID,
        patch_id: UUID,
    ) -> list[ValidationRunRecord]:
        return sorted(
            (
                record
                for record in self.runs
                if record.execution_id == execution_id and record.patch_id == patch_id
            ),
            key=lambda record: (record.attempt, record.suite_name),
        )

    async def max_attempt(self, execution_id: UUID, patch_id: UUID) -> int:
        attempts = [
            record.attempt
            for record in self.runs
            if record.execution_id == execution_id and record.patch_id == patch_id
        ]
        return max(attempts, default=0)


class InMemoryPullRequestStore(PullRequestStore):
    """Duplicate-safe pull-request ledger for unit and API tests."""

    def __init__(self) -> None:
        self.pull_requests: dict[UUID, PullRequestRecord] = {}

    async def add(self, record: PullRequestRecord) -> PullRequestRecord:
        self.pull_requests[record.id] = record
        return record

    async def get(
        self,
        execution_id: UUID,
        pull_request_id: UUID,
    ) -> PullRequestRecord | None:
        record = self.pull_requests.get(pull_request_id)
        if record is None or record.execution_id != execution_id:
            return None
        return record

    async def find_by_head(
        self,
        *,
        provider: str,
        repository: str,
        head_branch: str,
    ) -> PullRequestRecord | None:
        for record in self.pull_requests.values():
            if (
                record.provider == provider
                and record.repository == repository
                and record.head_branch == head_branch
            ):
                return record
        return None

    async def list_for_execution(self, execution_id: UUID) -> list[PullRequestRecord]:
        return sorted(
            (
                record
                for record in self.pull_requests.values()
                if record.execution_id == execution_id
            ),
            key=lambda record: (record.created_at, str(record.id)),
        )


class FakeValidationRunner:
    """Configurable deterministic runner; never executes a process."""

    def __init__(
        self,
        *,
        statuses: dict[str, ValidationStatus] | None = None,
        default: ValidationStatus = ValidationStatus.PASSED,
        fail_suites: set[str] | None = None,
    ) -> None:
        self.statuses = statuses or {}
        self.default = default
        self.fail_suites = fail_suites or set()
        self.calls: list[tuple[str, UUID, UUID, int]] = []

    async def run(
        self,
        handle: SandboxHandle,
        suite: ValidationSuite,
        *,
        execution_id: UUID,
        patch_id: UUID,
        attempt: int,
    ) -> SuiteOutcome:
        del handle
        self.calls.append((suite.name, execution_id, patch_id, attempt))
        if suite.name in self.fail_suites:
            msg = "configured runner failure"
            raise RuntimeError(msg)
        now = utcnow()
        return SuiteOutcome(
            suite_name=suite.name,
            gate=suite.gate,
            mandatory=suite.mandatory,
            status=self.statuses.get(suite.name, self.default),
            started_at=now,
            completed_at=now,
            exit_code=0,
            duration_ms=1,
            output_bytes=10,
            truncated=False,
            report_reference=f"validation/{execution_id}/{patch_id}/{attempt}-{suite.name}.log",
            runner_image_digest="sha256:" + "1" * 64,
        )


class InMemoryArtifactSource(ArtifactSource):
    """Map opaque CI references to bytes without touching the filesystem."""

    def __init__(self) -> None:
        self.artifacts: dict[str, ArtifactPayload] = {}

    def add(
        self,
        reference: str,
        data: bytes,
        *,
        content_type: str | None = None,
    ) -> None:
        self.artifacts[reference] = ArtifactPayload(
            reference=reference,
            data=data,
            content_type=content_type,
        )

    async def fetch(self, reference: str, *, max_bytes: int) -> ArtifactPayload:
        validate_artifact_reference(reference)
        payload = self.artifacts.get(reference)
        if payload is None:
            msg = f"artifact {reference} is not available"
            raise ArtifactNotFoundError(msg)
        if len(payload.data) > max_bytes:
            msg = f"artifact {reference} exceeds the {max_bytes}-byte limit"
            raise ArtifactTooLargeError(msg)
        return payload


class InMemoryEvidenceStore(EvidenceStore):
    """Idempotent evidence metadata store keyed by storage key."""

    def __init__(self) -> None:
        self.records: dict[UUID, EvidenceRecord] = {}

    async def add(self, record: EvidenceRecord) -> EvidenceRecord:
        for existing in self.records.values():
            if existing.storage_key == record.storage_key:
                return existing
        self.records[record.id] = record
        return record

    async def list_for_execution(self, execution_id: UUID) -> list[EvidenceRecord]:
        return sorted(
            (record for record in self.records.values() if record.execution_id == execution_id),
            key=lambda record: (record.created_at, str(record.id)),
        )

    async def get(
        self,
        execution_id: UUID,
        evidence_id: UUID,
    ) -> EvidenceRecord | None:
        record = self.records.get(evidence_id)
        if record is None or record.execution_id != execution_id:
            return None
        return record

    async def delete(self, evidence_id: UUID) -> None:
        self.records.pop(evidence_id, None)

    async def list_expired(
        self,
        *,
        now: datetime,
        limit: int,
    ) -> list[EvidenceRecord]:
        expired = sorted(
            (
                record
                for record in self.records.values()
                if record.expires_at is not None and record.expires_at <= now
            ),
            key=lambda record: (record.expires_at, str(record.id)),
        )
        return expired[:limit]


def signed_headers(
    body: bytes,
    secret: str,
    *,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Build valid CI authentication headers for a body."""

    issued_at = timestamp if timestamp is not None else int(time.time())
    stamp = str(issued_at)
    return {
        HEADER_TIMESTAMP: stamp,
        HEADER_SIGNATURE: compute_signature(secret=secret, timestamp=stamp, body=body),
    }


def valid_event_payload(**overrides: Any) -> dict[str, Any]:
    """Return a schema-valid event payload for tests."""

    payload: dict[str, Any] = {
        "event_id": "3f0f8f2a-2b1c-4f3d-9e4a-6b7c8d9e0f12",
        "schema_version": "1.0",
        "provider": "github_actions",
        "repository": "bank/example-checkout",
        "commit_sha": "0123456789abcdef0123456789abcdef01234567",
        "branch": "feature/checkout-fix",
        "run_id": "gh-run-987654321",
        "job_id": "playwright-chromium",
        "environment": "ephemeral-test",
        "test_framework": "playwright",
        "test_run_timestamp": "2026-01-01T12:00:00Z",
        "failed_tests": [
            {
                "test_id": "checkout.spec.ts::checkout succeeds",
                "file": "tests/checkout.spec.ts",
                "project": "chromium",
                "retry": 0,
                "error_type": "TimeoutError",
                "error_summary": "Expected locator to become visible",
            }
        ],
        "artifact_references": {
            "playwright_report": "artifact-7f3c-report",
            "trace": "artifact-7f3c-trace",
        },
    }
    payload.update(overrides)
    return payload
