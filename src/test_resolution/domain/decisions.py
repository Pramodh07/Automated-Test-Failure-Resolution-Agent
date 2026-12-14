"""Human review decisions.

A human decision is the only way an execution can leave human review. The agent
can never approve its own change, and an approval only authorizes the normal
repository review workflow: it does not merge or deploy anything.
"""

from __future__ import annotations

import re
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from test_resolution.domain.enums import ExecutionState

_DECISION_ACTOR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")

#: Identities or prefixes that must never be accepted for a human decision.
_RESERVED_ACTOR_PREFIXES: tuple[str, ...] = (
    "agent",
    "service",
    "system",
    "worker-",
    "test-resolution",
    "patch-",
    "sandbox",
    "ci-",
    "api-client",
)


class HumanDecision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    CLOSE = "close"


DECISION_STATE: dict[HumanDecision, ExecutionState] = {
    HumanDecision.APPROVE: ExecutionState.APPROVED,
    HumanDecision.REJECT: ExecutionState.CHANGES_REQUESTED,
    HumanDecision.CLOSE: ExecutionState.CLOSED,
}

DECISION_REASON: dict[HumanDecision, str] = {
    HumanDecision.APPROVE: "human reviewer approved the validated pull request",
    HumanDecision.REJECT: "human reviewer requested changes to the pull request",
    HumanDecision.CLOSE: "human reviewer closed the execution",
}


def is_reserved_actor(actor_id: str) -> bool:
    normalized = actor_id.strip().lower()
    return any(normalized.startswith(prefix) for prefix in _RESERVED_ACTOR_PREFIXES)


class DecisionRequest(BaseModel):
    """Strict request body for a human decision."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    decision: HumanDecision
    rationale: str = Field(min_length=3, max_length=2_000)

    @field_validator("rationale")
    @classmethod
    def _rationale_has_no_control_characters(cls, value: str) -> str:
        if "\x00" in value:
            msg = "rationale must not contain NUL bytes"
            raise ValueError(msg)
        return value


def validate_actor_id(actor_id: str) -> str:
    """Reject empty, malformed or service-like human identities."""

    if not _DECISION_ACTOR.fullmatch(actor_id):
        msg = "human actor identity is malformed"
        raise ValueError(msg)
    if is_reserved_actor(actor_id):
        msg = "service and agent identities cannot record human decisions"
        raise ValueError(msg)
    return actor_id
