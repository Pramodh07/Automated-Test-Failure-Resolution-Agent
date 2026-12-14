"""Durable evidence metadata port.

Only redacted metadata and opaque storage keys are persisted. The application
never sees SQLAlchemy rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from test_resolution.domain.enums import (
    EvidenceClassification,
    EvidenceKind,
    RedactionStatus,
)


@dataclass(frozen=True, slots=True)
class EvidenceRecord:
    """Provenance and lifecycle metadata for one stored artifact."""

    id: UUID
    execution_id: UUID
    kind: EvidenceKind
    storage_key: str
    content_hash: str
    source: str
    source_reference: str
    mime_type: str
    size_bytes: int
    redaction_status: RedactionStatus
    classification: EvidenceClassification
    created_at: datetime
    expires_at: datetime | None


class EvidenceStore(Protocol):
    """Idempotent evidence metadata persistence."""

    async def add(self, record: EvidenceRecord) -> EvidenceRecord:
        """Insert metadata or return the existing row for the same storage key."""
        ...

    async def list_for_execution(self, execution_id: UUID) -> list[EvidenceRecord]: ...

    async def get(self, execution_id: UUID, evidence_id: UUID) -> EvidenceRecord | None: ...

    async def delete(self, evidence_id: UUID) -> None: ...

    async def list_expired(
        self,
        *,
        now: datetime,
        limit: int,
    ) -> list[EvidenceRecord]: ...
