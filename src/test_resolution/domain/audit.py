"""Audit event value objects and tamper-evident hash chaining.

Audit records are append-only. Each record carries the hash of the previous
record in the same execution chain, so deleting or editing history breaks the
chain and is detectable. The database trigger in migration ``0001`` already
rejects ``UPDATE`` and ``DELETE``; this module defines the chain itself.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from test_resolution.domain.enums import ActorType
from test_resolution.domain.hashing import canonical_json, sha256_hex

_ACTION_PATTERN = r"^[a-z][a-z0-9_.]{2,127}$"


class AuditEventDraft(BaseModel):
    """A pending audit event, before the store assigns an ID and chain hash."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    execution_id: UUID | None = None
    actor_type: ActorType
    actor_id: str = Field(min_length=1, max_length=255)
    action: str = Field(min_length=3, max_length=128, pattern=_ACTION_PATTERN)
    decision: str | None = Field(default=None, max_length=64)
    metadata: dict[str, Any] = Field(default_factory=dict)
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("occurred_at")
    @classmethod
    def _timestamp_is_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            msg = "audit timestamps must be timezone-aware"
            raise ValueError(msg)
        return value


def compute_event_hash(
    *,
    event_id: UUID,
    previous_event_hash: str | None,
    draft: AuditEventDraft,
) -> str:
    """Hash one audit record together with its predecessor hash.

    The event ID is part of the hashed payload so that two identical actions in
    the same instant produce different, chain-linked hashes.
    """

    material = {
        "id": str(event_id),
        "execution_id": str(draft.execution_id) if draft.execution_id else None,
        "actor_type": draft.actor_type.value,
        "actor_id": draft.actor_id,
        "action": draft.action,
        "decision": draft.decision,
        "metadata": draft.metadata,
        "occurred_at": draft.occurred_at.astimezone(UTC).isoformat(),
        "previous_event_hash": previous_event_hash,
    }
    return sha256_hex(canonical_json(material))
