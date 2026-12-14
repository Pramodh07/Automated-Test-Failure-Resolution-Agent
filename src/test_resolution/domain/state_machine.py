"""Deterministic workflow state machine.

Python owns every state transition; the LLM never does. Illegal transitions are
rejected before any side effect. Every accepted transition produces an immutable
:class:`Transition` value that later phases persist and audit.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from types import MappingProxyType

from pydantic import BaseModel, ConfigDict, Field, field_validator

from test_resolution.domain.enums import ActorType, ExecutionState

# Transitions are the ones defined by the specification's state diagram. The
# only addition is a terminal FAILED path from active states for unrecoverable
# system errors (worker crash, exhausted infrastructure), which the diagram
# models implicitly through the terminal state list.
ALLOWED_TRANSITIONS: Mapping[ExecutionState, frozenset[ExecutionState]] = MappingProxyType(
    {
        ExecutionState.RECEIVED: frozenset(
            {ExecutionState.VALIDATING_EVENT, ExecutionState.FAILED}
        ),
        ExecutionState.VALIDATING_EVENT: frozenset(
            {ExecutionState.REJECTED, ExecutionState.QUEUED, ExecutionState.FAILED}
        ),
        ExecutionState.QUEUED: frozenset(
            {ExecutionState.COLLECTING_EVIDENCE, ExecutionState.FAILED}
        ),
        ExecutionState.COLLECTING_EVIDENCE: frozenset(
            {
                ExecutionState.CLASSIFYING,
                ExecutionState.NEEDS_HUMAN_REVIEW,
                ExecutionState.FAILED,
            }
        ),
        ExecutionState.CLASSIFYING: frozenset(
            {
                ExecutionState.INVESTIGATING,
                ExecutionState.NEEDS_HUMAN_REVIEW,
                ExecutionState.FAILED,
            }
        ),
        ExecutionState.INVESTIGATING: frozenset(
            {
                ExecutionState.PATCH_PLANNING,
                ExecutionState.NEEDS_HUMAN_REVIEW,
                ExecutionState.FAILED,
            }
        ),
        ExecutionState.PATCH_PLANNING: frozenset(
            {ExecutionState.POLICY_CHECK, ExecutionState.FAILED}
        ),
        ExecutionState.POLICY_CHECK: frozenset(
            {ExecutionState.BLOCKED, ExecutionState.PATCHING, ExecutionState.FAILED}
        ),
        ExecutionState.PATCHING: frozenset({ExecutionState.VALIDATING, ExecutionState.FAILED}),
        ExecutionState.VALIDATING: frozenset(
            {
                ExecutionState.PR_READY,
                ExecutionState.INVESTIGATING,
                ExecutionState.NEEDS_HUMAN_REVIEW,
                ExecutionState.FAILED,
            }
        ),
        ExecutionState.PR_READY: frozenset({ExecutionState.PR_CREATED, ExecutionState.FAILED}),
        ExecutionState.PR_CREATED: frozenset({ExecutionState.HUMAN_REVIEW, ExecutionState.FAILED}),
        ExecutionState.HUMAN_REVIEW: frozenset(
            {
                ExecutionState.APPROVED,
                ExecutionState.CHANGES_REQUESTED,
                ExecutionState.CLOSED,
                ExecutionState.FAILED,
            }
        ),
        ExecutionState.REJECTED: frozenset(),
        ExecutionState.BLOCKED: frozenset(),
        ExecutionState.NEEDS_HUMAN_REVIEW: frozenset(),
        ExecutionState.APPROVED: frozenset(),
        ExecutionState.CHANGES_REQUESTED: frozenset(),
        ExecutionState.CLOSED: frozenset(),
        ExecutionState.FAILED: frozenset(),
    }
)

TERMINAL_STATES: frozenset[ExecutionState] = frozenset(
    state for state, targets in ALLOWED_TRANSITIONS.items() if not targets
)

_CORRELATION_ID_PATTERN = r"^[A-Za-z0-9._:-]{1,128}$"


class IllegalStateTransitionError(ValueError):
    """Raised when a caller attempts a transition not permitted by the machine."""

    def __init__(self, previous_state: ExecutionState, new_state: ExecutionState) -> None:
        self.previous_state = previous_state
        self.new_state = new_state
        super().__init__(f"illegal transition from '{previous_state.value}' to '{new_state.value}'")


class Transition(BaseModel):
    """Immutable record of one accepted state change.

    Every field required by the specification is present so the value can be
    persisted verbatim in the ``audit_events`` table and shipped to a SIEM.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    execution_id: str = Field(min_length=1, max_length=64)
    previous_state: ExecutionState
    new_state: ExecutionState
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    actor_type: ActorType
    actor_id: str = Field(min_length=1, max_length=255)
    reason: str = Field(min_length=1, max_length=2000)
    correlation_id: str = Field(min_length=1, max_length=128, pattern=_CORRELATION_ID_PATTERN)
    evidence_reference: str | None = Field(default=None, max_length=1024)
    policy_decision_reference: str | None = Field(default=None, max_length=1024)

    @field_validator("occurred_at")
    @classmethod
    def _timestamp_is_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            msg = "occurred_at must be timezone-aware"
            raise ValueError(msg)
        return value


def allowed_next_states(state: ExecutionState) -> frozenset[ExecutionState]:
    """Return the immutable set of legal successor states."""

    return ALLOWED_TRANSITIONS[state]


def can_transition(previous_state: ExecutionState, new_state: ExecutionState) -> bool:
    """Return ``True`` only if ``previous_state -> new_state`` is legal."""

    return new_state in ALLOWED_TRANSITIONS[previous_state]


def is_terminal(state: ExecutionState) -> bool:
    """Return ``True`` when no outgoing transition exists for ``state``."""

    return not ALLOWED_TRANSITIONS[state]


def transition(
    *,
    execution_id: str,
    previous_state: ExecutionState,
    new_state: ExecutionState,
    actor_type: ActorType,
    actor_id: str,
    reason: str,
    correlation_id: str,
    occurred_at: datetime | None = None,
    evidence_reference: str | None = None,
    policy_decision_reference: str | None = None,
) -> Transition:
    """Validate and build a transition record.

    Raises:
        IllegalStateTransitionError: if the transition is not permitted.
    """

    if not can_transition(previous_state, new_state):
        raise IllegalStateTransitionError(previous_state, new_state)

    return Transition(
        execution_id=execution_id,
        previous_state=previous_state,
        new_state=new_state,
        occurred_at=occurred_at if occurred_at is not None else datetime.now(UTC),
        actor_type=actor_type,
        actor_id=actor_id,
        reason=reason,
        correlation_id=correlation_id,
        evidence_reference=evidence_reference,
        policy_decision_reference=policy_decision_reference,
    )
