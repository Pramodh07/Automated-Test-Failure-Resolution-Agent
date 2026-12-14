"""Unit tests for evidence-grounded root-cause models."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from test_resolution.domain.enums import FailureCategory
from test_resolution.domain.models import EvidenceReference, RootCauseAssessment


def assessment(**overrides: object) -> RootCauseAssessment:
    payload: dict[str, object] = {
        "category": FailureCategory.TEST_DEFECT,
        "summary": "The submit button label changed from Pay to Confirm payment.",
        "confidence": 0.86,
        "evidence": [EvidenceReference(evidence_id="ev-1", reason="DOM snapshot shows new label")],
        "alternative_hypotheses": ["Frontend deploy partially rolled out"],
        "recommended_next_action": "Update the locator to the accessible button name.",
        "requires_human_investigation": False,
    }
    payload.update(overrides)
    return RootCauseAssessment.model_validate(payload)


def test_valid_assessment_round_trips() -> None:
    result = assessment()
    assert result.category is FailureCategory.TEST_DEFECT
    assert result.evidence[0].evidence_id == "ev-1"


def test_security_related_requires_human_investigation() -> None:
    with pytest.raises(ValidationError, match="security_related"):
        assessment(
            category=FailureCategory.SECURITY_RELATED,
            requires_human_investigation=False,
        )


def test_security_related_is_allowed_with_human_escalation() -> None:
    result = assessment(
        category=FailureCategory.SECURITY_RELATED,
        requires_human_investigation=True,
    )
    assert result.requires_human_investigation is True


def test_unknown_requires_human_investigation() -> None:
    with pytest.raises(ValidationError, match="unknown"):
        assessment(category=FailureCategory.UNKNOWN, requires_human_investigation=False)


def test_unknown_may_have_no_evidence() -> None:
    result = assessment(
        category=FailureCategory.UNKNOWN,
        evidence=[],
        requires_human_investigation=True,
    )
    assert result.evidence == []


@pytest.mark.parametrize(
    "category",
    [
        FailureCategory.APPLICATION_BUG,
        FailureCategory.TEST_DEFECT,
        FailureCategory.FLAKY_TEST,
        FailureCategory.TEST_DATA,
        FailureCategory.ENVIRONMENT,
        FailureCategory.INFRASTRUCTURE,
    ],
)
def test_non_unknown_categories_require_evidence(category: FailureCategory) -> None:
    with pytest.raises(ValidationError, match="evidence"):
        assessment(category=category, evidence=[])


@pytest.mark.parametrize("confidence", [-0.01, 1.01, 2.0])
def test_confidence_is_bounded(confidence: float) -> None:
    with pytest.raises(ValidationError):
        assessment(confidence=confidence)


def test_summary_cannot_be_blank() -> None:
    with pytest.raises(ValidationError):
        assessment(summary="   ")


def test_alternative_hypotheses_cannot_contain_blank_entries() -> None:
    with pytest.raises(ValidationError):
        assessment(alternative_hypotheses=["valid", "  "])


def test_evidence_reason_must_be_meaningful() -> None:
    with pytest.raises(ValidationError):
        EvidenceReference(evidence_id="ev-1", reason="  ")
