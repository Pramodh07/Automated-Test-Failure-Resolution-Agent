"""Unit tests for the audit hash chain."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from test_resolution.domain.audit import AuditEventDraft, compute_event_hash
from test_resolution.domain.enums import ActorType


def make_draft(**overrides: object) -> AuditEventDraft:
    values: dict[str, object] = {
        "execution_id": uuid.uuid4(),
        "actor_type": ActorType.SERVICE,
        "actor_id": "worker-1",
        "action": "execution.state_changed",
        "decision": "queued",
        "metadata": {"previous_state": "received", "reason": "ok"},
        "occurred_at": datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
    }
    values.update(overrides)
    return AuditEventDraft.model_validate(values)


def test_hash_is_deterministic() -> None:
    draft = make_draft()
    event_id = uuid.uuid4()
    first = compute_event_hash(event_id=event_id, previous_event_hash=None, draft=draft)
    second = compute_event_hash(event_id=event_id, previous_event_hash=None, draft=draft)
    assert first == second


def test_metadata_key_order_does_not_change_hash() -> None:
    event_id = uuid.uuid4()
    draft = make_draft(metadata={"a": 1, "b": 2})
    reordered = draft.model_copy(update={"metadata": {"b": 2, "a": 1}})
    assert compute_event_hash(
        event_id=event_id, previous_event_hash=None, draft=draft
    ) == compute_event_hash(event_id=event_id, previous_event_hash=None, draft=reordered)


def test_previous_hash_binds_the_chain() -> None:
    draft = make_draft()
    event_id = uuid.uuid4()
    genesis = compute_event_hash(event_id=event_id, previous_event_hash=None, draft=draft)
    chained = compute_event_hash(event_id=event_id, previous_event_hash=genesis, draft=draft)
    assert genesis != chained


def test_event_id_changes_hash() -> None:
    draft = make_draft()
    first = compute_event_hash(event_id=uuid.uuid4(), previous_event_hash=None, draft=draft)
    second = compute_event_hash(event_id=uuid.uuid4(), previous_event_hash=None, draft=draft)
    assert first != second


def test_naive_timestamp_is_rejected() -> None:
    with pytest.raises(ValidationError):
        make_draft(occurred_at=datetime(2026, 1, 1, 12, 0))


def test_invalid_action_name_is_rejected() -> None:
    with pytest.raises(ValidationError):
        make_draft(action="Not Valid Action")
