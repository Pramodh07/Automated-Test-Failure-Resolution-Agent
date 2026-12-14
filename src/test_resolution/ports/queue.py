"""Durable job queue port.

The Phase 2 adapter is a PostgreSQL transactional-outbox table. Claims use
``FOR UPDATE SKIP LOCKED`` plus a lease so a crashed worker's job becomes
visible again after the lease expires, without losing the job.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from test_resolution.domain.enums import JobStage


@dataclass(frozen=True, slots=True)
class QueueJob:
    """One claimed unit of durable work."""

    id: UUID
    execution_id: UUID
    stage: JobStage
    idempotency_key: str
    attempts: int
    max_attempts: int
    payload: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class FailureOutcome:
    """Result of reporting a failed job.

    ``applied`` is ``False`` when the lease had already expired and another
    worker reclaimed the job, so this worker must not touch the execution.
    """

    applied: bool
    dead_lettered: bool
    available_at: datetime | None


class JobQueue(Protocol):
    async def schedule(
        self,
        *,
        execution_id: UUID,
        stage: JobStage,
        idempotency_key: str,
        payload: Mapping[str, Any],
        max_attempts: int,
    ) -> bool:
        """Publish a job unless the idempotency key already exists.

        Returns ``True`` when a new durable row was created and ``False`` when an
        existing job was found. Safe to call on every replay.
        """
        ...

    async def claim(self, *, batch_size: int, lease_seconds: int) -> list[QueueJob]:
        """Lease up to ``batch_size`` pending or expired jobs.

        Claiming increments the attempt counter; the implementation must never
        hand the same live lease to two workers.
        """
        ...

    async def complete(self, job: QueueJob) -> None:
        """Mark a claimed job succeeded.

        Implementations must fence on the attempt number so a worker whose lease
        expired cannot complete a job that another worker has reclaimed.
        """
        ...

    async def fail(
        self,
        job: QueueJob,
        *,
        error: str,
        base_delay_seconds: float,
    ) -> FailureOutcome:
        """Schedule a retry or move the job to the dead-letter state."""
        ...

    async def depth(self) -> int:
        """Return the number of pending or currently leased jobs."""
        ...
