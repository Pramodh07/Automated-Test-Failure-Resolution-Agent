"""Typed domain models for evidence-grounded conclusions.

Windowing and schema validation live here so that no workflow decision is ever
made from free-form model prose.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from test_resolution.domain.enums import FailureCategory


class DomainModel(BaseModel):
    """Base class for immutable domain value objects."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


class EvidenceReference(DomainModel):
    """A pointer to a stored evidence item, with the reason it matters.

    ``evidence_id`` is an opaque internal identifier, never a raw URL or a
    customer-facing artifact link.
    """

    evidence_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=1000)


class RootCauseAssessment(DomainModel):
    """Evidence-grounded root-cause conclusion produced by a bounded LLM call.

    The classification is *not* trusted on its own: the orchestrator applies
    policy on top of it. Security-related and unknown failures must always be
    escalated to a human.
    """

    category: FailureCategory
    summary: str = Field(min_length=1, max_length=2000)
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[EvidenceReference] = Field(default_factory=list, max_length=100)
    alternative_hypotheses: list[str] = Field(default_factory=list, max_length=20)
    recommended_next_action: str = Field(min_length=1, max_length=2000)
    requires_human_investigation: bool

    @field_validator("alternative_hypotheses")
    @classmethod
    def _hypotheses_are_non_empty(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value]
        if any(not item for item in cleaned):
            msg = "alternative hypotheses must not contain empty entries"
            raise ValueError(msg)
        return cleaned

    @model_validator(mode="after")
    def _enforce_safety_invariants(self) -> RootCauseAssessment:
        if (
            self.category is FailureCategory.SECURITY_RELATED
            and not self.requires_human_investigation
        ):
            msg = "security_related classifications must require human investigation"
            raise ValueError(msg)
        if self.category is FailureCategory.UNKNOWN and not self.requires_human_investigation:
            msg = "unknown classifications must require human investigation"
            raise ValueError(msg)
        if self.category is not FailureCategory.UNKNOWN and not self.evidence:
            msg = "non-unknown classifications must cite at least one evidence item"
            raise ValueError(msg)
        return self
