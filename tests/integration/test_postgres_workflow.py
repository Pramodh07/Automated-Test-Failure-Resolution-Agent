"""PostgreSQL integration tests for persistence, leasing and audit chaining.

These tests exercise behaviour that an in-memory fake cannot prove: atomic
outbox inserts, ``FOR UPDATE SKIP LOCKED`` claiming, lease expiry, attempt
fencing and the append-only audit trigger. They are skipped unless
``TEST_DATABASE_URL`` points at a disposable PostgreSQL database, for example::

    $env:TEST_DATABASE_URL = "postgresql+asyncpg://app:app@localhost:5432/test_agent_test"

The suite truncates workflow tables before and after each test, so it must
never be pointed at a shared or production database.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from test_resolution.adapters.artifacts.local import LocalArtifactSource
from test_resolution.adapters.database.engine import Database
from test_resolution.adapters.database.evidence import SqlAlchemyEvidenceStore
from test_resolution.adapters.database.repositories import SqlAlchemyWorkflowStore
from test_resolution.adapters.queue.database import PostgresJobQueue
from test_resolution.adapters.storage.local import LocalArtifactStore
from test_resolution.application.evidence import EvidenceService
from test_resolution.config.settings import AppEnvironment, Settings, get_settings
from test_resolution.domain.enums import (
    ActorType,
    EvidenceClassification,
    EvidenceKind,
    ExecutionState,
    JobStage,
    JobStatus,
    RedactionStatus,
)
from test_resolution.domain.errors import ConcurrentTransitionError
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.evidence import content_hash
from test_resolution.domain.state_machine import transition
from test_resolution.ports.evidence import EvidenceRecord
from test_resolution.ports.repository import CreationResult
from test_resolution.workers.execution_worker import ExecutionWorker
from tests.support.fakes import valid_event_payload

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        not os.environ.get("TEST_DATABASE_URL"),
        reason="TEST_DATABASE_URL is not set",
    ),
]

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
ROOT = Path(__file__).resolve().parents[2]
CORRELATION_ID = "postgres-correlation"


@pytest.fixture(scope="session")
def migrated_database() -> Iterator[None]:
    """Apply migrations once against the disposable test database."""

    from alembic import command
    from alembic.config import Config

    previous_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = TEST_DATABASE_URL
    get_settings.cache_clear()
    try:
        command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
        yield
    finally:
        if previous_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous_url
        get_settings.cache_clear()


async def _truncate(database: Database) -> None:
    async with database.session() as session:
        await session.execute(
            text("TRUNCATE TABLE executions, audit_events RESTART IDENTITY CASCADE")
        )


@pytest_asyncio.fixture
async def database(migrated_database: None) -> AsyncIterator[Database]:
    """Yield a fresh connection pool against a truncated schema."""

    connection = Database(
        TEST_DATABASE_URL,
        pool_size=5,
        max_overflow=5,
        connect_timeout_seconds=5.0,
    )
    await _truncate(connection)
    try:
        yield connection
    finally:
        await _truncate(connection)
        await connection.dispose()


@pytest.fixture
def store(database: Database) -> SqlAlchemyWorkflowStore:
    return SqlAlchemyWorkflowStore(database)


@pytest.fixture
def queue(database: Database) -> PostgresJobQueue:
    return PostgresJobQueue(database)


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": AppEnvironment.TEST,
        "ci_webhook_secret": "postgres-test-secret",
        "git_allowed_repositories": "bank/example-checkout",
        "git_allowed_branches": "feature/*",
        "queue_retry_base_seconds": 0.1,
        "queue_batch_size": 10,
        "queue_lease_seconds": 30,
        "queue_max_attempts": 3,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def make_event(**overrides: Any) -> FailureEvent:
    payload = valid_event_payload()
    payload.update(overrides)
    return FailureEvent.model_validate(payload)


async def create_execution(
    store: SqlAlchemyWorkflowStore,
    *,
    event: FailureEvent | None = None,
    max_attempts: int = 3,
) -> CreationResult:
    return await store.create_execution(
        event=event or make_event(),
        correlation_id=CORRELATION_ID,
        actor_id="ci-webhook",
        job_stage=JobStage.VALIDATE_EVENT,
        max_attempts=max_attempts,
    )


async def scalar(database: Database, statement: str, **params: Any) -> Any:
    async with database.session() as session:
        return await session.scalar(text(statement), params)


async def execute(database: Database, statement: str, **params: Any) -> None:
    async with database.session() as session:
        await session.execute(text(statement), params)


async def queue_rows(database: Database) -> list[Any]:
    async with database.session() as session:
        result = await session.execute(
            text(
                "SELECT id, status, attempts, available_at, lease_expires_at, last_error "
                "FROM queue_jobs ORDER BY created_at"
            )
        )
        return list(result)


async def audit_rows(database: Database, execution_id: Any) -> list[Any]:
    async with database.session() as session:
        result = await session.execute(
            text(
                "SELECT action, decision, previous_event_hash, event_hash, created_at "
                "FROM audit_events WHERE execution_id = :execution_id "
                "ORDER BY created_at"
            ),
            {"execution_id": execution_id},
        )
        return list(result)


async def test_creation_is_atomic_with_event_audit_and_job(
    database: Database,
    store: SqlAlchemyWorkflowStore,
) -> None:
    event = make_event()
    result = await create_execution(store, event=event)

    assert result.duplicate is False
    assert result.execution.status is ExecutionState.RECEIVED
    assert result.execution.correlation_id == CORRELATION_ID

    stored = await store.get_failure_event(result.execution.id)
    assert stored == event

    rows = await audit_rows(database, result.execution.id)
    assert [row.action for row in rows] == ["execution.received"]
    assert rows[0].previous_event_hash is None
    assert rows[0].event_hash

    jobs = await queue_rows(database)
    assert len(jobs) == 1
    assert jobs[0].status == JobStatus.PENDING.value
    assert jobs[0].attempts == 0


async def test_duplicate_event_does_not_create_a_second_execution(
    database: Database,
    store: SqlAlchemyWorkflowStore,
) -> None:
    first = await create_execution(store)
    second = await create_execution(store)

    assert second.duplicate is True
    assert second.payload_mismatch is False
    assert second.execution.id == first.execution.id
    assert await scalar(database, "SELECT count(*) FROM executions") == 1
    assert await scalar(database, "SELECT count(*) FROM failure_events") == 1
    assert await scalar(database, "SELECT count(*) FROM queue_jobs") == 1
    assert await scalar(database, "SELECT count(*) FROM audit_events") == 1


async def test_duplicate_event_with_new_content_reports_a_mismatch(
    store: SqlAlchemyWorkflowStore,
) -> None:
    event_id = str(uuid4())
    await create_execution(store, event=make_event(event_id=event_id))

    payload = valid_event_payload(event_id=event_id)
    payload["failed_tests"][0]["error_summary"] = "different failure"
    changed = FailureEvent.model_validate(payload)

    result = await create_execution(store, event=changed)
    assert result.duplicate is True
    assert result.payload_mismatch is True


async def test_claim_leases_a_job_exactly_once(
    database: Database,
    store: SqlAlchemyWorkflowStore,
    queue: PostgresJobQueue,
) -> None:
    await create_execution(store)

    claimed = await queue.claim(batch_size=5, lease_seconds=30)
    assert len(claimed) == 1
    assert claimed[0].attempts == 1
    assert claimed[0].stage is JobStage.VALIDATE_EVENT

    again = await queue.claim(batch_size=5, lease_seconds=30)
    assert again == []

    await queue.complete(claimed[0])
    rows = await queue_rows(database)
    assert rows[0].status == JobStatus.COMPLETED.value
    assert rows[0].lease_expires_at is None


async def test_expired_lease_is_reclaimed_and_old_attempt_is_fenced(
    database: Database,
    store: SqlAlchemyWorkflowStore,
    queue: PostgresJobQueue,
) -> None:
    await create_execution(store)
    first = (await queue.claim(batch_size=1, lease_seconds=30))[0]

    await execute(
        database,
        "UPDATE queue_jobs SET lease_expires_at = :expired WHERE id = :id",
        expired=datetime.now(UTC) - timedelta(seconds=1),
        id=first.id,
    )

    second = (await queue.claim(batch_size=1, lease_seconds=30))[0]
    assert second.id == first.id
    assert second.attempts == first.attempts + 1

    # The stale lease holder must not complete or fail the reclaimed job.
    await queue.complete(first)
    rows = await queue_rows(database)
    assert rows[0].status == JobStatus.IN_PROGRESS.value

    outcome = await queue.fail(first, error="stale worker", base_delay_seconds=1.0)
    assert outcome.applied is False

    await queue.complete(second)
    rows = await queue_rows(database)
    assert rows[0].status == JobStatus.COMPLETED.value


async def test_failure_schedules_retry_with_backoff(
    database: Database,
    store: SqlAlchemyWorkflowStore,
    queue: PostgresJobQueue,
) -> None:
    await create_execution(store, max_attempts=3)
    job = (await queue.claim(batch_size=1, lease_seconds=30))[0]

    outcome = await queue.fail(job, error="transient", base_delay_seconds=10.0)
    assert outcome.applied is True
    assert outcome.dead_lettered is False
    assert outcome.available_at is not None

    rows = await queue_rows(database)
    assert rows[0].status == JobStatus.PENDING.value
    assert rows[0].last_error == "transient"
    assert rows[0].available_at > datetime.now(UTC)

    # Not yet due: the backoff must be respected.
    assert await queue.claim(batch_size=1, lease_seconds=30) == []

    await execute(
        database,
        "UPDATE queue_jobs SET available_at = :due WHERE id = :id",
        due=datetime.now(UTC) - timedelta(seconds=1),
        id=job.id,
    )
    retried = (await queue.claim(batch_size=1, lease_seconds=30))[0]
    assert retried.attempts == 2


async def test_exhausted_retry_budget_dead_letters(
    database: Database,
    store: SqlAlchemyWorkflowStore,
    queue: PostgresJobQueue,
) -> None:
    await create_execution(store, max_attempts=1)
    job = (await queue.claim(batch_size=1, lease_seconds=30))[0]

    outcome = await queue.fail(job, error="permanent", base_delay_seconds=10.0)
    assert outcome.applied is True
    assert outcome.dead_lettered is True

    rows = await queue_rows(database)
    assert rows[0].status == JobStatus.DEAD_LETTER.value


async def test_concurrent_claims_never_overlap(
    store: SqlAlchemyWorkflowStore,
    queue: PostgresJobQueue,
) -> None:
    await create_execution(store, event=make_event(event_id=str(uuid4())))
    await create_execution(store, event=make_event(event_id=str(uuid4())))

    first, second = await asyncio.gather(
        queue.claim(batch_size=1, lease_seconds=30),
        queue.claim(batch_size=1, lease_seconds=30),
    )
    assert len(first) == 1
    assert len(second) == 1
    assert first[0].id != second[0].id


async def test_transition_persists_and_chains_audit(
    database: Database,
    store: SqlAlchemyWorkflowStore,
) -> None:
    created = await create_execution(store)
    record = transition(
        execution_id=str(created.execution.id),
        previous_state=ExecutionState.RECEIVED,
        new_state=ExecutionState.VALIDATING_EVENT,
        actor_type=ActorType.SERVICE,
        actor_id="worker-1",
        reason="claimed for validation",
        correlation_id=CORRELATION_ID,
    )
    updated = await store.apply_transition(record)
    assert updated.status is ExecutionState.VALIDATING_EVENT

    rows = await audit_rows(database, created.execution.id)
    assert [row.action for row in rows] == ["execution.received", "execution.state_changed"]
    assert rows[1].previous_event_hash == rows[0].event_hash
    assert rows[1].event_hash != rows[0].event_hash

    # Replaying the same transition is a no-op, not a second audit record.
    replayed = await store.apply_transition(record)
    assert replayed.status is ExecutionState.VALIDATING_EVENT
    assert len(await audit_rows(database, created.execution.id)) == 2

    stale = transition(
        execution_id=str(created.execution.id),
        previous_state=ExecutionState.RECEIVED,
        new_state=ExecutionState.FAILED,
        actor_type=ActorType.SYSTEM,
        actor_id="worker-2",
        reason="stale worker",
        correlation_id=CORRELATION_ID,
    )
    with pytest.raises(ConcurrentTransitionError):
        await store.apply_transition(stale)


async def test_audit_history_cannot_be_updated_or_deleted(
    database: Database,
    store: SqlAlchemyWorkflowStore,
) -> None:
    created = await create_execution(store)

    with pytest.raises(DBAPIError):
        await execute(
            database,
            "UPDATE audit_events SET actor_id = 'tampered' WHERE execution_id = :id",
            id=created.execution.id,
        )
    with pytest.raises(DBAPIError):
        await execute(
            database,
            "DELETE FROM audit_events WHERE execution_id = :id",
            id=created.execution.id,
        )

    assert await scalar(database, "SELECT count(*) FROM audit_events") == 1


async def test_worker_advances_persisted_execution_to_queued(
    database: Database,
    store: SqlAlchemyWorkflowStore,
    queue: PostgresJobQueue,
) -> None:
    created = await create_execution(store)
    worker = ExecutionWorker(
        store=store,
        queue=queue,
        settings=make_settings(),
        worker_id="postgres-worker",
    )

    processed = await worker.run_once()
    assert processed == 1

    execution = await store.get_execution(created.execution.id)
    assert execution is not None
    assert execution.status is ExecutionState.QUEUED

    rows = await audit_rows(database, created.execution.id)
    assert [row.decision for row in rows] == [
        ExecutionState.RECEIVED.value,
        ExecutionState.VALIDATING_EVENT.value,
        ExecutionState.QUEUED.value,
    ]
    assert rows[2].previous_event_hash == rows[1].event_hash
    assert (await queue_rows(database))[0].status == JobStatus.COMPLETED.value


async def test_worker_rejection_is_persisted(
    database: Database,
    store: SqlAlchemyWorkflowStore,
    queue: PostgresJobQueue,
) -> None:
    created = await create_execution(store)
    worker = ExecutionWorker(
        store=store,
        queue=queue,
        settings=make_settings(git_allowed_repositories="bank/other"),
        worker_id="postgres-worker",
    )

    await worker.run_once()

    execution = await store.get_execution(created.execution.id)
    assert execution is not None
    assert execution.status is ExecutionState.REJECTED
    assert (await queue_rows(database))[0].status == JobStatus.COMPLETED.value


async def test_schedule_is_idempotent(
    database: Database,
    store: SqlAlchemyWorkflowStore,
    queue: PostgresJobQueue,
) -> None:
    created = await create_execution(store)
    key = f"{created.execution.id}:{JobStage.COLLECT_EVIDENCE.value}"

    first = await queue.schedule(
        execution_id=created.execution.id,
        stage=JobStage.COLLECT_EVIDENCE,
        idempotency_key=key,
        payload={},
        max_attempts=3,
    )
    second = await queue.schedule(
        execution_id=created.execution.id,
        stage=JobStage.COLLECT_EVIDENCE,
        idempotency_key=key,
        payload={},
        max_attempts=3,
    )

    assert first is True
    assert second is False
    assert (
        await scalar(
            database,
            "SELECT count(*) FROM queue_jobs WHERE idempotency_key = :key",
            key=key,
        )
        == 1
    )


async def test_failure_signature_is_persisted(
    store: SqlAlchemyWorkflowStore,
) -> None:
    created = await create_execution(store)
    digest = "a" * 64

    updated = await store.set_failure_signature(created.execution.id, digest)

    assert updated is not None
    assert updated.failure_signature == digest
    stored = await store.get_execution(created.execution.id)
    assert stored is not None
    assert stored.failure_signature == digest
    with pytest.raises(ValueError, match="SHA-256"):
        await store.set_failure_signature(created.execution.id, "not-a-digest")


async def test_evidence_metadata_insert_is_idempotent(
    database: Database,
    store: SqlAlchemyWorkflowStore,
) -> None:
    created = await create_execution(store)
    evidence_store = SqlAlchemyEvidenceStore(database)
    digest = content_hash(b"redacted")
    now = datetime.now(UTC)
    record = EvidenceRecord(
        id=uuid4(),
        execution_id=created.execution.id,
        kind=EvidenceKind.CONSOLE_LOG,
        storage_key=f"executions/{created.execution.id}/evidence/console_log/{digest}",
        content_hash=digest,
        source="ci_artifact",
        source_reference="console",
        mime_type="text/plain",
        size_bytes=8,
        redaction_status=RedactionStatus.REDACTED,
        classification=EvidenceClassification.CONFIDENTIAL,
        created_at=now,
        expires_at=now + timedelta(days=30),
    )

    first = await evidence_store.add(record)
    second = await evidence_store.add(replace(record, id=uuid4()))

    assert first.id == second.id
    assert await scalar(database, "SELECT count(*) FROM evidence") == 1
    listed = await evidence_store.list_for_execution(created.execution.id)
    assert [item.id for item in listed] == [first.id]


async def test_evidence_service_persists_redacted_artifact(
    database: Database,
    store: SqlAlchemyWorkflowStore,
    tmp_path: Path,
) -> None:
    created = await create_execution(store)
    source_root = tmp_path / "artifacts"
    source_root.mkdir()
    report = {
        "suites": [
            {
                "title": "root",
                "file": "tests/checkout.spec.ts",
                "specs": [
                    {
                        "title": "checkout succeeds",
                        "file": "tests/checkout.spec.ts",
                        "tests": [
                            {
                                "projectName": "chromium",
                                "results": [
                                    {
                                        "status": "failed",
                                        "error": {
                                            "message": (
                                                "TimeoutError: password=supersecret "
                                                "customer jane.doe@example.com"
                                            )
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ]
    }
    (source_root / "artifact-7f3c-report").write_text(
        json.dumps(report),
        encoding="utf-8",
    )
    settings = make_settings(
        object_storage_root=str(tmp_path / "objects"),
        artifact_source_root=str(source_root),
    )
    evidence_store = SqlAlchemyEvidenceStore(database)
    service = EvidenceService(
        store=store,
        evidence_store=evidence_store,
        artifact_store=LocalArtifactStore(settings.object_storage_root),
        artifact_source=LocalArtifactSource(settings.artifact_source_root),
        settings=settings,
        actor_id="postgres-evidence",
    )

    result = await service.collect(created.execution.id)

    assert len(result.collected) == 1
    record = result.collected[0]
    assert record.kind is EvidenceKind.PLAYWRIGHT_REPORT
    stored = (tmp_path / "objects" / record.storage_key).read_bytes()
    assert b"supersecret" not in stored
    assert b"jane.doe@example.com" not in stored
    assert b"[REDACTED:secret]" in stored
    execution = await store.get_execution(created.execution.id)
    assert execution is not None
    assert execution.failure_signature is not None
