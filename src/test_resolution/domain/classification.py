"""Deterministic policy applied on top of a model classification.

The model proposes; Python decides. A classification is eligible for automatic
investigation only when it is evidence-grounded, non-security, non-unknown, not
flagged for human review and above the configured confidence threshold.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from test_resolution.domain.enums import FailureCategory
from test_resolution.domain.errors import ClassificationValidationError
from test_resolution.domain.models import RootCauseAssessment


@dataclass(frozen=True, slots=True)
class ClassificationDecision:
    """Workflow routing decision derived from a model assessment."""

    auto_investigate: bool
    reason: str


def ensure_citations_are_known(
    assessment: RootCauseAssessment,
    allowed_evidence_ids: Iterable[str],
) -> None:
    """Reject a classification that cites evidence the execution does not own.

    Hallucinated IDs are treated as invalid output rather than as weak evidence.
    """

    allowed = set(allowed_evidence_ids)
    unknown = [
        reference.evidence_id
        for reference in assessment.evidence
        if reference.evidence_id not in allowed
    ]
    if unknown:
        msg = "classification cites evidence that is not part of this execution"
        raise ClassificationValidationError(msg)


def decide_classification(
    assessment: RootCauseAssessment,
    *,
    min_confidence: float,
) -> ClassificationDecision:
    """Apply the non-negotiable escalation policy."""

    if assessment.category is FailureCategory.SECURITY_RELATED:
        return ClassificationDecision(
            auto_investigate=False,
            reason="security-related failures require human review",
        )
    if assessment.category is FailureCategory.UNKNOWN:
        return ClassificationDecision(
            auto_investigate=False,
            reason="unknown classifications require human review",
        )
    if assessment.requires_human_investigation:
        return ClassificationDecision(
            auto_investigate=False,
            reason="the model requested human investigation",
        )
    if assessment.confidence < min_confidence:
        return ClassificationDecision(
            auto_investigate=False,
            reason="confidence is below the auto-investigation threshold",
        )
    if not assessment.evidence:
        return ClassificationDecision(
            auto_investigate=False,
            reason="the classification does not cite evidence",
        )
    return ClassificationDecision(
        auto_investigate=True,
        reason="evidence-grounded classification is eligible for investigation",
    )
