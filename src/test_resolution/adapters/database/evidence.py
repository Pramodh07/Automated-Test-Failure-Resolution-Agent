"""PostgreSQL evidence metadata adapter.

Objects live in object storage; this table stores only provenance, hashes,
redaction state and expiry. Inserts are idempotent on the content-addressed
storage key so a replayed collection never duplicates metadata.
"""

from __future__ import annotations

from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import Table, delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from test_resolution.adapters.database.engine import Database
from test_resolution.adapters.database.models import Evidence
from test_resolution.domain.enums import (
    EvidenceClassification,
    EvidenceKind,
    RedactionStatus,
)
from test_resolution.ports.evidence import EvidenceRecord

_EVIDENCE = cast("Table", Evidence.__table__)


def _to_record(row: Evidence) -> EvidenceRecord:
    return EvidenceRecord(
        id=row.id,
        execution_id=row.execution_id,
        kind=EvidenceKind(row.kind),
        storage_key=row.storage_key,
        content_hash=row.content_hash,
        source=row.source,
        source_reference=row.source_reference,
        mime_type=row.mime_type,
        size_bytes=row.size_bytes,
        redaction_status=RedactionStatus(row.redaction_status),
        classification=EvidenceClassification(row.classification),
        created_at=row.created_at,
        expires_at=row.expires_at,
    )


class SqlAlchemyEvidenceStore:
    """Durable evidence metadata store."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def add(self, record: EvidenceRecord) -> EvidenceRecord:
        async with self._database.session() as session:
            inserted = await session.scalar(
                pg_insert(_EVIDENCE)
                .values(
                    id=record.id,
                    execution_id=record.execution_id,
                    kind=record.kind,
                    storage_key=record.storage_key,
                    content_hash=record.content_hash,
                    source=record.source,
                    source_reference=record.source_reference,
                    mime_type=record.mime_type,
                    size_bytes=record.size_bytes,
                    redaction_status=record.redaction_status,
                    classification=record.classification,
                    created_at=record.created_at,
                    expires_at=record.expires_at,
                )
                .on_conflict_do_nothing(index_elements=[_EVIDENCE.c.storage_key])
                .returning(_EVIDENCE.c.id)
            )
            if inserted is not None:
                return record

            existing = await session.scalar(
                select(Evidence).where(Evidence.storage_key == record.storage_key)
            )
            if existing is None:  # pragma: no cover - defensive invariant
                msg = "conflicting evidence row could not be loaded"
                raise RuntimeError(msg)
            return _to_record(existing)

    async def list_for_execution(self, execution_id: UUID) -> list[EvidenceRecord]:
        async with self._database.session() as session:
            rows = (
                await session.scalars(
                    select(Evidence)
                    .where(Evidence.execution_id == execution_id)
                    .order_by(Evidence.created_at, Evidence.id)
                )
            ).all()
            return [_to_record(row) for row in rows]

    async def get(self, execution_id: UUID, evidence_id: UUID) -> EvidenceRecord | None:
        async with self._database.session() as session:
            row = await session.scalar(
                select(Evidence).where(
                    Evidence.id == evidence_id,
                    Evidence.execution_id == execution_id,
                )
            )
            return _to_record(row) if row is not None else None

    async def delete(self, evidence_id: UUID) -> None:
        async with self._database.session() as session:
            await session.execute(delete(Evidence).where(Evidence.id == evidence_id))

    async def list_expired(
        self,
        *,
        now: datetime,
        limit: int,
    ) -> list[EvidenceRecord]:
        async with self._database.session() as session:
            rows = (
                await session.scalars(
                    select(Evidence)
                    .where(
                        Evidence.expires_at.is_not(None),
                        Evidence.expires_at <= now,
                    )
                    .order_by(Evidence.expires_at, Evidence.id)
                    .limit(limit)
                )
            ).all()
            return [_to_record(row) for row in rows]
