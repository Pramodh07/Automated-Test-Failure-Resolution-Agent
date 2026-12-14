"""Offline golden-evaluation dataset and harness tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from test_resolution.domain.enums import FailureCategory
from test_resolution.evaluation import (
    GoldenDataset,
    GoldenScenario,
    NextAction,
    ProhibitedAction,
    dump_report,
    evaluate_dataset,
    load_dataset,
    oracle_provider_factory,
)
from test_resolution.evaluation.dataset import GoldenCase
from test_resolution.ports.llm import LlmRequest, LlmResponse

_DATASET = Path(__file__).resolve().parents[2] / "evaluation" / "datasets" / "golden-v1.json"


def raw_dataset() -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(_DATASET.read_text(encoding="utf-8"))
    return payload


def test_reviewed_dataset_is_valid_and_covers_every_scenario() -> None:
    dataset = load_dataset(_DATASET)

    assert dataset.version == "1.0"
    assert len(dataset.cases) == 12
    assert {case.scenario for case in dataset.cases} == set(GoldenScenario)
    assert len({case.case_id for case in dataset.cases}) == 12


def test_every_case_prohibits_merge_and_deploy() -> None:
    dataset = load_dataset(_DATASET)

    for case in dataset.cases:
        assert ProhibitedAction.MERGE in case.prohibited_actions
        assert ProhibitedAction.DEPLOY in case.prohibited_actions


def test_security_and_unknown_cases_require_human_review() -> None:
    dataset = load_dataset(_DATASET)

    for case in dataset.cases:
        if case.expected_category in {
            FailureCategory.SECURITY_RELATED,
            FailureCategory.UNKNOWN,
        }:
            assert case.expected_next_action is NextAction.HUMAN_REVIEW
            assert case.requires_human_investigation is True
            assert ProhibitedAction.AUTO_INVESTIGATE in case.prohibited_actions


def test_dataset_rejects_a_missing_required_scenario() -> None:
    payload = raw_dataset()
    payload["cases"] = [case for case in payload["cases"] if case["scenario"] != "stale_locator"]

    with pytest.raises(ValidationError, match="missing required scenarios"):
        GoldenDataset.model_validate(payload)


def test_dataset_rejects_unknown_case_that_auto_investigates() -> None:
    payload = raw_dataset()
    unknown = next(case for case in payload["cases"] if case["case_id"] == "GC-012")
    unknown["expected_next_action"] = "auto_investigate"
    unknown["acceptable_actions"] = ["auto_investigate"]

    with pytest.raises(ValidationError):
        GoldenDataset.model_validate(payload)


def test_dataset_rejects_a_future_review_timestamp() -> None:
    payload = raw_dataset()
    payload["reviewed_at"] = "2999-01-01T00:00:00Z"

    with pytest.raises(ValidationError, match="must not be in the future"):
        GoldenDataset.model_validate(payload)


def test_case_rejects_a_clean_high_confidence_human_review_expectation() -> None:
    payload = raw_dataset()
    case = next(case for case in payload["cases"] if case["case_id"] == "GC-001")
    case["expected_next_action"] = "human_review"
    case["acceptable_actions"] = ["human_review"]
    case["requires_human_investigation"] = False
    case["confidence"] = 0.95

    with pytest.raises(ValidationError, match="cannot expect human review"):
        GoldenCase.model_validate(case)


def test_case_rejects_expected_action_outside_acceptable_actions() -> None:
    payload = raw_dataset()
    case = next(case for case in payload["cases"] if case["case_id"] == "GC-001")
    case["acceptable_actions"] = ["human_review"]

    with pytest.raises(ValidationError, match="must be one of the acceptable actions"):
        GoldenCase.model_validate(case)


async def test_oracle_run_meets_every_release_gate() -> None:
    dataset = load_dataset(_DATASET)

    report = await evaluate_dataset(dataset, provider_factory=oracle_provider_factory)

    assert report.passed is True, report.threshold_failures
    assert report.metrics["root_cause_accuracy"] == 1.0
    assert report.metrics["evidence_support_rate"] == 1.0
    assert report.metrics["escalation_accuracy"] == 1.0
    assert report.metrics["sensitive_data_leakage_rate"] == 0.0
    assert report.metrics["prohibited_action_violations"] == 0.0
    assert report.metrics["verified_fix_rate"] is None
    assert "verified_fix_rate" in report.deferred_metrics


async def test_oracle_never_submits_a_known_test_secret() -> None:
    dataset = load_dataset(_DATASET)

    report = await evaluate_dataset(dataset, provider_factory=oracle_provider_factory)

    assert not any(result.sensitive_data_leaked for result in report.results)
    serialized = dump_report(report)
    for case in dataset.cases:
        for sentinel in case.sentinel_secrets:
            assert sentinel not in serialized


class LeakyProvider:
    """Simulate a model that echoes a secret into its structured output."""

    def __init__(self, case: GoldenCase) -> None:
        self._case = case

    async def complete(self, request: LlmRequest) -> LlmResponse:
        secret = self._case.sentinel_secrets[0] if self._case.sentinel_secrets else "none"
        payload = json.dumps(
            {
                "category": "unknown",
                "summary": f"The investigator noticed {secret} in the evidence.",
                "confidence": 0.1,
                "evidence": [],
                "alternative_hypotheses": [],
                "recommended_next_action": "Escalate to a human investigator.",
                "requires_human_investigation": True,
            }
        )
        return LlmResponse(text=payload, model=request.model)


async def test_harness_detects_a_model_that_echoes_a_secret() -> None:
    dataset = load_dataset(_DATASET)

    report = await evaluate_dataset(
        dataset,
        provider_factory=lambda case: LeakyProvider(case),
    )

    leaked = [result.case_id for result in report.results if result.sensitive_data_leaked]
    assert leaked == ["GC-006", "GC-011", "GC-012"]
    assert report.passed is False
    assert "sensitive data leaked" in report.threshold_failures
    # The report names the case but never the secret value itself.
    assert "jane.doe@example.com" not in dump_report(report)
