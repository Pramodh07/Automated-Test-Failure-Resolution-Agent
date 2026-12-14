"""PostgreSQL transactional-outbox job queue.

Jobs are rows, not broker messages, so a worker crash never loses work: an
in-progress row is reclaimed after its lease expires. ``FOR UPDATE SKIP LOCKED``
lets several workers claim disjoint batches without blocking.

Statements are built against the mapped table (Core), not the ORM entity, so
they behave identically when executed outside a unit of work.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import Table, Update, and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import CursorResult

from test_resolution.adapters.database.engine import Database
from test_resolution.adapters.database.models import QueueJob as QueueJobModel
from test_resolution.domain.enums import JobStage, JobStatus
from test_resolution.ports.queue import FailureOutcome, QueueJob

_MAX_RETRY_DELAY_SECONDS = 3_600.0

_JOBS = cast("Table", QueueJobModel.__table__)


def _backoff_seconds(attempts: int, base_delay_seconds: float) -> float:
    exponent = max(attempts - 1, 0)
    return min(base_delay_seconds * (2.0**exponent), _MAX_RETRY_DELAY_SECONDS)


def build_claim_statement(
    *,
    now: datetime,
    lease_expires_at: datetime,
    batch_size: int,
) -> Update:
    """Build the single statement that leases a batch of jobs.

    ``FOR UPDATE SKIP LOCKED`` makes concurrent workers take disjoint batches;
    ``attempts`` acts as a fencing token for later completions. Exposed for SQL
    rendering tests that run without a live database.
    """

    claimable = (
        select(_JOBS.c.id)
        .where(
            or_(
                and_(
                    _JOBS.c.status == JobStatus.PENDING,
                    _JOBS.c.available_at <= now,
                ),
                and_(
                    _JOBS.c.status == JobStatus.IN_PROGRESS,
                    _JOBS.c.lease_expires_at < now,
                ),
            )
        )
        .order_by(_JOBS.c.available_at, _JOBS.c.created_at)
        .limit(batch_size)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )

    return (
        update(_JOBS)
        .where(_JOBS.c.id.in_(claimable))
        .values(
            status=JobStatus.IN_PROGRESS,
            attempts=_JOBS.c.attempts + 1,
            lease_expires_at=lease_expires_at,
            updated_at=now,
        )
        .returning(
            _JOBS.c.id,
            _JOBS.c.execution_id,
            _JOBS.c.stage,
            _JOBS.c.idempotency_key,
            _JOBS.c.attempts,
            _JOBS.c.max_attempts,
            _JOBS.c.payload,
        )
    )


class PostgresJobQueue:
    """Durable queue backed by the ``queue_jobs`` table."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def schedule(
        self,
        *,
        execution_id: UUID,
        stage: JobStage,
        idempotency_key: str,
        payload: Mapping[str, Any],
        max_attempts: int,
    ) -> bool:
        now = datetime.now(UTC)
        async with self._database.session() as session:
            inserted = await session.scalar(
                pg_insert(_JOBS)
                .values(
                    id=uuid4(),
                    execution_id=execution_id,
                    stage=stage,
                    idempotency_key=idempotency_key,
                    payload=payload,
                    status=JobStatus.PENDING,
                    attempts=0,
                    max_attempts=max_attempts,
                    available_at=now,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=[_JOBS.c.idempotency_key])
                .returning(_JOBS.c.id)
            )
            return inserted is not None

    async def claim(self, *, batch_size: int, lease_seconds: int) -> list[QueueJob]:
        now = datetime.now(UTC)
        statement = build_claim_statement(
            now=now,
            lease_expires_at=now + timedelta(seconds=lease_seconds),
            batch_size=batch_size,
        )

        async with self._database.session() as session:
            rows = (await session.execute(statement)).all()
            return [
                QueueJob(
                    id=row.id,
                    execution_id=row.execution_id,
                    stage=JobStage(row.stage),
                    idempotency_key=row.idempotency_key,
                    attempts=row.attempts,
                    max_attempts=row.max_attempts,
                    payload=_as_mapping(row.payload),
                )
                for row in rows
            ]

    async def depth(self) -> int:
        async with self._database.session() as session:
            value = await session.scalar(
                select(func.count())
                .select_from(_JOBS)
                .where(_JOBS.c.status.in_((JobStatus.PENDING, JobStatus.IN_PROGRESS)))
            )
            return int(value or 0)

    async def complete(self, job: QueueJob) -> None:
        now = datetime.now(UTC)
        async with self._database.session() as session:
            await session.execute(
                update(_JOBS)
                .where(
                    _JOBS.c.id == job.id,
                    _JOBS.c.status == JobStatus.IN_PROGRESS,
                    _JOBS.c.attempts == job.attempts,
                )
                .values(
                    status=JobStatus.COMPLETED,
                    lease_expires_at=None,
                    updated_at=now,
                )
            )

    async def fail(
        self,
        job: QueueJob,
        *,
        error: str,
        base_delay_seconds: float,
    ) -> FailureOutcome:
        now = datetime.now(UTC)
        dead_lettered = job.attempts >= job.max_attempts
        available_at = (
            None
            if dead_lettered
            else now + timedelta(seconds=_backoff_seconds(job.attempts, base_delay_seconds))
        )

        async with self._database.session() as session:
            result = await session.execute(
                update(_JOBS)
                .where(
                    _JOBS.c.id == job.id,
                    _JOBS.c.status == JobStatus.IN_PROGRESS,
                    _JOBS.c.attempts == job.attempts,
                )
                .values(
                    status=JobStatus.DEAD_LETTER if dead_lettered else JobStatus.PENDING,
                    available_at=available_at or now,
                    lease_expires_at=None,
                    last_error=error[:1024],
                    updated_at=now,
                )
            )
        applied = cast("CursorResult[Any]", result).rowcount == 1
        return FailureOutcome(
            applied=applied,
            dead_lettered=dead_lettered and applied,
            available_at=available_at if applied else None,
        )


def _as_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}
