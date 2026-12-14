"""Database adapter that streams audit events into the SIEM exporter.

The exporter never participates in request handling. It reads committed audit
rows in ``(created_at, id)`` order so a checkpoint is a stable cursor even when
two events share the same timestamp.
"""

from __future__ import annotations

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from test_resolution.adapters.database.engine import Database
from test_resolution.adapters.database.models import AuditEvent
from test_resolution.operations.audit_export import (
    AuditExportCheckpoint,
    AuditExportRecord,
)


class SqlAlchemyAuditExportSource:
    """Read-only audit cursor backed by PostgreSQL."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def fetch_after(
        self,
        checkpoint: AuditExportCheckpoint,
        *,
        limit: int,
    ) -> list[AuditExportRecord]:
        if limit < 1:
            msg = "audit export limit must be positive"
            raise ValueError(msg)
        statement: Select[tuple[AuditEvent]] = select(AuditEvent).order_by(
            AuditEvent.created_at.asc(), AuditEvent.id.asc()
        )
        if checkpoint.last_created_at is not None and checkpoint.last_event_id is not None:
            statement = statement.where(
                or_(
                    AuditEvent.created_at > checkpoint.last_created_at,
                    and_(
                        AuditEvent.created_at == checkpoint.last_created_at,
                        AuditEvent.id > checkpoint.last_event_id,
                    ),
                )
            )
        statement = statement.limit(limit)
        async with self._database.session() as session:
            return await _fetch(session, statement)


async def _fetch(
    session: AsyncSession,
    statement: Select[tuple[AuditEvent]],
) -> list[AuditExportRecord]:
    result = await session.scalars(statement)
    return [
        AuditExportRecord(
            id=row.id,
            execution_id=row.execution_id,
            actor_type=row.actor_type.value,
            actor_id=row.actor_id,
            action=row.action,
            decision=row.decision,
            metadata=row.metadata_redacted,
            previous_event_hash=row.previous_event_hash,
            event_hash=row.event_hash,
            created_at=row.created_at,
        )
        for row in result
    ]
