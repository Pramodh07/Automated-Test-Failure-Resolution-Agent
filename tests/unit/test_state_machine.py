"""Unit tests for the deterministic workflow state machine."""

from __future__ import annotations

from datetime import UTC, datetime
from itertools import pairwise

import pytest
from pydantic import ValidationError

from test_resolution.domain.enums import ActorType, ExecutionState
from test_resolution.domain.state_machine import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATES,
    IllegalStateTransitionError,
    Transition,
    allowed_next_states,
    can_transition,
    is_terminal,
    transition,
)

HAPPY_PATH = (
    ExecutionState.RECEIVED,
    ExecutionState.VALIDATING_EVENT,
    ExecutionState.QUEUED,
    ExecutionState.COLLECTING_EVIDENCE,
    ExecutionState.CLASSIFYING,
    ExecutionState.INVESTIGATING,
    ExecutionState.PATCH_PLANNING,
    ExecutionState.POLICY_CHECK,
    ExecutionState.PATCHING,
    ExecutionState.VALIDATING,
    ExecutionState.PR_READY,
    ExecutionState.PR_CREATED,
    ExecutionState.HUMAN_REVIEW,
    ExecutionState.APPROVED,
)


def _make_transition(
    previous: ExecutionState,
    new: ExecutionState,
    **overrides: object,
) -> Transition:
    payload: dict[str, object] = {
        "execution_id": "exec-1",
        "previous_state": previous,
        "new_state": new,
        "actor_type": ActorType.SERVICE,
        "actor_id": "orchestrator",
        "reason": "unit test",
        "correlation_id": "corr-1",
    }
    payload.update(overrides)
    return transition(**payload)  # type: ignore[arg-type]


def test_happy_path_transitions_are_allowed() -> None:
    for previous, new in pairwise(HAPPY_PATH):
        assert can_transition(previous, new)
        record = _make_transition(previous, new)
        assert record.previous_state is previous
        assert record.new_state is new


def test_illegal_contextual_transitions_are_rejected() -> None:
    illegal_pairs = [
        (ExecutionState.RECEIVED, ExecutionState.APPROVED),
        (ExecutionState.QUEUED, ExecutionState.INVESTIGATING),
        (ExecutionState.CLASSIFYING, ExecutionState.PATCHING),
        (ExecutionState.POLICY_CHECK, ExecutionState.VALIDATING),
        (ExecutionState.PR_READY, ExecutionState.HUMAN_REVIEW),
        (ExecutionState.APPROVED, ExecutionState.RECEIVED),
        (ExecutionState.REJECTED, ExecutionState.QUEUED),
    ]
    for previous, new in illegal_pairs:
        with pytest.raises(IllegalStateTransitionError):
            _make_transition(previous, new)


def test_terminal_states_have_no_outgoing_transitions() -> None:
    assert {
        ExecutionState.REJECTED,
        ExecutionState.BLOCKED,
        ExecutionState.NEEDS_HUMAN_REVIEW,
        ExecutionState.APPROVED,
        ExecutionState.CHANGES_REQUESTED,
        ExecutionState.CLOSED,
        ExecutionState.FAILED,
    } == TERMINAL_STATES
    for state in TERMINAL_STATES:
        assert is_terminal(state)
        assert allowed_next_states(state) == frozenset()


def test_failed_is_reachable_from_every_active_state() -> None:
    active_states = set(ExecutionState) - TERMINAL_STATES
    for state in active_states:
        assert can_transition(state, ExecutionState.FAILED)


def test_every_state_has_a_branch() -> None:
    assert set(ALLOWED_TRANSITIONS) == set(ExecutionState)


def test_transition_requires_timezone_aware_timestamp() -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        Transition(
            execution_id="exec-1",
            previous_state=ExecutionState.RECEIVED,
            new_state=ExecutionState.VALIDATING_EVENT,
            occurred_at=datetime(2026, 1, 1, 12, 0, 0),
            actor_type=ActorType.SERVICE,
            actor_id="orchestrator",
            reason="test",
            correlation_id="corr-1",
        )


def test_transition_rejects_empty_reason_and_bad_correlation_id() -> None:
    with pytest.raises(ValidationError):
        _make_transition(
            ExecutionState.RECEIVED,
            ExecutionState.VALIDATING_EVENT,
            reason="   ",
        )
    with pytest.raises(ValidationError):
        _make_transition(
            ExecutionState.RECEIVED,
            ExecutionState.VALIDATING_EVENT,
            correlation_id="bad correlation id!",
        )


def test_transition_is_immutable() -> None:
    record = _make_transition(ExecutionState.RECEIVED, ExecutionState.VALIDATING_EVENT)
    with pytest.raises(ValidationError):
        record.reason = "changed"  # type: ignore[misc]


def test_transition_records_references() -> None:
    record = _make_transition(
        ExecutionState.VALIDATING,
        ExecutionState.PR_READY,
        occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
        evidence_reference="evidence/42",
        policy_decision_reference="policy/7",
    )
    assert record.evidence_reference == "evidence/42"
    assert record.policy_decision_reference == "policy/7"
    assert record.occurred_at == datetime(2026, 1, 1, tzinfo=UTC)
