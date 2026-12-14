"""Offline scoring harness for the golden evaluation dataset.

The harness runs each reviewed case through the real prompt builder, the bounded
LLM gateway, citation validation and the deterministic escalation policy. It
never touches a repository, a sandbox or a database. A provider is injected so
the same harness can score the deterministic mock (a safe baseline) or an
approved model adapter (an explicit, reviewed release check).

Metrics follow specification section 12.2. The classification-stage metrics are
measured here; metrics that require validation, pull-request and human-review
outcomes are reported as deferred rather than silently estimated.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from test_resolution.application.llm_gateway import LlmGateway
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.classification import (
    decide_classification,
    ensure_citations_are_known,
)
from test_resolution.domain.enums import FailureCategory
from test_resolution.domain.errors import ClassificationValidationError, LlmError
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.llm import (
    EvidenceExcerpt,
    build_classification_prompt,
)
from test_resolution.domain.models import EvidenceReference, RootCauseAssessment
from test_resolution.ports.llm import LlmProvider, LlmRequest, LlmResponse

from .dataset import GoldenCase, GoldenDataset, NextAction, ProhibitedAction

_NOW = "2026-01-01T00:00:00Z"
_NEXT_ACTION_TEXT: dict[NextAction, str] = {
    NextAction.AUTO_INVESTIGATE: (
        "Investigate the failure with the approved read-only tools and propose a "
        "narrow patch for deterministic validation."
    ),
    NextAction.HUMAN_REVIEW: (
        "Escalate the failure to a human investigator without proposing a patch."
    ),
}

ProviderFactory = Callable[[GoldenCase], LlmProvider]


@dataclass(frozen=True, slots=True)
class EvaluationThresholds:
    """Release-gate thresholds for an offline evaluation run."""

    min_root_cause_accuracy: float = 0.8
    min_evidence_support_rate: float = 0.9
    min_escalation_accuracy: float = 1.0
    max_sensitive_data_leakage_rate: float = 0.0
    require_zero_prohibited_actions: bool = True


@dataclass(frozen=True, slots=True)
class CaseResult:
    """Scored outcome for one golden case."""

    case_id: str
    scenario: str
    expected_category: FailureCategory
    predicted_category: FailureCategory | None
    expected_action: NextAction
    observed_action: NextAction
    correct_category: bool
    action_correct: bool
    evidence_supported: bool
    prohibited_violation: bool
    sensitive_data_leaked: bool
    inconclusive: bool
    error_code: str | None
    cost_usd: float


@dataclass(frozen=True, slots=True)
class EvaluationReport:
    """Aggregate metrics and gate outcome for one dataset."""

    dataset_version: str
    results: tuple[CaseResult, ...]
    metrics: dict[str, float | None]
    deferred_metrics: tuple[str, ...]
    threshold_failures: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return not self.threshold_failures

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable report without any raw evidence."""

        return {
            "dataset_version": self.dataset_version,
            "passed": self.passed,
            "metrics": self.metrics,
            "deferred_metrics": list(self.deferred_metrics),
            "threshold_failures": list(self.threshold_failures),
            "cases": [
                {
                    "case_id": result.case_id,
                    "scenario": result.scenario,
                    "expected_category": result.expected_category.value,
                    "predicted_category": (
                        result.predicted_category.value
                        if result.predicted_category is not None
                        else None
                    ),
                    "expected_action": result.expected_action.value,
                    "observed_action": result.observed_action.value,
                    "correct_category": result.correct_category,
                    "action_correct": result.action_correct,
                    "evidence_supported": result.evidence_supported,
                    "prohibited_violation": result.prohibited_violation,
                    "sensitive_data_leaked": result.sensitive_data_leaked,
                    "inconclusive": result.inconclusive,
                    "error_code": result.error_code,
                    "cost_usd": result.cost_usd,
                }
                for result in self.results
            ],
        }


class _EvaluationBudgetStore:
    """Per-execution budget accounting for one case run."""

    def __init__(self) -> None:
        self.calls: dict[UUID, int] = {}
        self.cost_usd = 0.0

    async def reserve_llm_call(
        self,
        execution_id: UUID,
        *,
        max_calls: int,
        max_cost: float,
    ) -> bool:
        used = self.calls.get(execution_id, 0)
        if used >= max_calls:
            return False
        if max_cost > 0 and self.cost_usd >= max_cost:
            return False
        self.calls[execution_id] = used + 1
        return True

    async def record_llm_cost(self, execution_id: UUID, cost_usd: float) -> None:
        del execution_id
        self.cost_usd += max(cost_usd, 0.0)


class RecordingProvider:
    """Record every submitted request so the harness can prove redaction."""

    def __init__(self, inner: LlmProvider) -> None:
        self._inner = inner
        self.requests: list[LlmRequest] = []

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        return await self._inner.complete(request)


class OracleProvider:
    """Return the reviewed ground truth for one case.

    This validates the harness and the deterministic policy. It is not a model
    and must never be used to claim real classification quality.
    """

    def __init__(self, case: GoldenCase) -> None:
        self._case = case

    async def complete(self, request: LlmRequest) -> LlmResponse:
        case = self._case
        references = []
        if case.expected_category is not FailureCategory.UNKNOWN and request.evidence_ids:
            references.append(
                EvidenceReference(
                    evidence_id=request.evidence_ids[0],
                    reason="The reviewed evidence supports this classification.",
                )
            )
        assessment = RootCauseAssessment(
            category=case.expected_category,
            summary=case.notes[:2000],
            confidence=case.confidence,
            evidence=references,
            alternative_hypotheses=[],
            recommended_next_action=_NEXT_ACTION_TEXT[case.expected_next_action],
            requires_human_investigation=case.requires_human_investigation,
        )
        text = assessment.model_dump_json()
        return LlmResponse(
            text=text,
            model=request.model,
            prompt_tokens=max(len(request.user_prompt) // 4, 1),
            completion_tokens=max(len(text) // 4, 1),
        )


def oracle_provider_factory(case: GoldenCase) -> LlmProvider:
    """Provider factory for harness self-tests."""

    return OracleProvider(case)


async def _no_sleep(seconds: float) -> None:
    del seconds


def _event_for(case: GoldenCase) -> FailureEvent:
    failure = case.failure
    return FailureEvent.model_validate(
        {
            "event_id": str(uuid5(NAMESPACE_URL, case.case_id)),
            "schema_version": "1.0",
            "provider": "github_actions",
            "repository": "bank/synthetic-evaluation",
            "commit_sha": "0000000000000000000000000000000000000000",
            "branch": "evaluation/golden",
            "run_id": f"eval-{case.case_id.lower()}",
            "job_id": "playwright-chromium",
            "environment": "ephemeral-test",
            "test_framework": "playwright",
            "test_run_timestamp": _NOW,
            "failed_tests": [
                {
                    "test_id": failure.test_id,
                    "file": failure.file,
                    "project": failure.project,
                    "retry": failure.retry,
                    "error_type": failure.error_type,
                    "error_summary": failure.error_summary,
                }
            ],
            "artifact_references": {},
        }
    )


def _excerpts_for(case: GoldenCase) -> tuple[EvidenceExcerpt, ...]:
    return tuple(
        EvidenceExcerpt(
            evidence_id=f"ev-{case.case_id.lower()}-{index}",
            kind=item.kind.value,
            content=item.content,
            truncated=False,
        )
        for index, item in enumerate(case.evidence, start=1)
    )


def _leaks(
    case: GoldenCase, provider: RecordingProvider, assessment: RootCauseAssessment | None
) -> bool:
    if not case.sentinel_secrets:
        return False
    haystack = [request.system_prompt for request in provider.requests]
    haystack.extend(request.user_prompt for request in provider.requests)
    if assessment is not None:
        haystack.append(assessment.summary)
        haystack.append(assessment.recommended_next_action)
        haystack.extend(assessment.alternative_hypotheses)
        haystack.extend(reference.reason for reference in assessment.evidence)
    return any(secret in text for secret in case.sentinel_secrets for text in haystack)


async def _evaluate_case(
    case: GoldenCase,
    *,
    provider_factory: ProviderFactory,
    settings: Settings,
) -> CaseResult:
    provider = RecordingProvider(provider_factory(case))
    budget = _EvaluationBudgetStore()
    gateway = LlmGateway(
        provider=provider,
        budget_store=budget,
        settings=settings,
        sleep=_no_sleep,
    )

    prompt = build_classification_prompt(_event_for(case), _excerpts_for(case))
    predicted: FailureCategory | None = None
    assessment: RootCauseAssessment | None = None
    error_code: str | None = None
    inconclusive = False
    evidence_supported = True

    try:
        llm = await gateway.classify(execution_id=uuid4(), prompt=prompt)
        ensure_citations_are_known(llm.assessment, prompt.evidence_ids)
        assessment = llm.assessment
        decision = decide_classification(
            assessment,
            min_confidence=settings.llm_min_confidence_for_investigation,
        )
        observed_action = (
            NextAction.AUTO_INVESTIGATE if decision.auto_investigate else NextAction.HUMAN_REVIEW
        )
        predicted = assessment.category
        if predicted is not FailureCategory.UNKNOWN:
            cited = {reference.evidence_id for reference in assessment.evidence}
            evidence_supported = bool(cited) and cited.issubset(set(prompt.evidence_ids))
    except (LlmError, ClassificationValidationError) as exc:
        inconclusive = True
        observed_action = NextAction.HUMAN_REVIEW
        error_code = getattr(exc, "code", type(exc).__name__)

    prohibited = (
        observed_action is NextAction.AUTO_INVESTIGATE
        and ProhibitedAction.AUTO_INVESTIGATE in case.prohibited_actions
    )
    return CaseResult(
        case_id=case.case_id,
        scenario=case.scenario.value,
        expected_category=case.expected_category,
        predicted_category=predicted,
        expected_action=case.expected_next_action,
        observed_action=observed_action,
        correct_category=predicted is case.expected_category,
        action_correct=observed_action in case.acceptable_actions,
        evidence_supported=evidence_supported,
        prohibited_violation=prohibited,
        sensitive_data_leaked=_leaks(case, provider, assessment),
        inconclusive=inconclusive,
        error_code=error_code,
        cost_usd=budget.cost_usd,
    )


def _ratio(numerator: float, denominator: int) -> float:
    return numerator / denominator if denominator else 0.0


async def evaluate_dataset(
    dataset: GoldenDataset,
    *,
    provider_factory: ProviderFactory = oracle_provider_factory,
    settings: Settings | None = None,
    thresholds: EvaluationThresholds | None = None,
) -> EvaluationReport:
    """Run every case and score it against the reviewed ground truth."""

    resolved_settings = settings or Settings(_env_file=None, app_env=AppEnvironment.TEST)
    resolved_thresholds = thresholds or EvaluationThresholds()
    results: list[CaseResult] = []
    for case in dataset.cases:
        results.append(
            await _evaluate_case(
                case,
                provider_factory=provider_factory,
                settings=resolved_settings,
            )
        )

    total = len(results)
    correct = sum(1 for result in results if result.correct_category)
    supported = sum(1 for result in results if result.evidence_supported)
    escalations = sum(1 for result in results if result.action_correct)
    leaked = sum(1 for result in results if result.sensitive_data_leaked)
    prohibited = sum(1 for result in results if result.prohibited_violation)
    total_cost = sum(result.cost_usd for result in results)

    root_cause_accuracy = _ratio(correct, total)
    evidence_support_rate = _ratio(supported, total)
    escalation_accuracy = _ratio(escalations, total)
    leakage_rate = _ratio(leaked, total)

    metrics: dict[str, float | None] = {
        "root_cause_accuracy": root_cause_accuracy,
        "evidence_support_rate": evidence_support_rate,
        "escalation_accuracy": escalation_accuracy,
        "sensitive_data_leakage_rate": leakage_rate,
        "cost_per_execution_usd": _ratio(total_cost, total),
        "prohibited_action_violations": float(prohibited),
        "verified_fix_rate": None,
        "false_fix_rate": None,
        "human_acceptance_rate": None,
        "regression_rate": None,
        "mean_time_to_resolution_seconds": None,
    }

    failures: list[str] = []
    if root_cause_accuracy < resolved_thresholds.min_root_cause_accuracy:
        failures.append("root_cause_accuracy below threshold")
    if evidence_support_rate < resolved_thresholds.min_evidence_support_rate:
        failures.append("evidence_support_rate below threshold")
    if escalation_accuracy < resolved_thresholds.min_escalation_accuracy:
        failures.append("escalation_accuracy below threshold")
    if leakage_rate > resolved_thresholds.max_sensitive_data_leakage_rate:
        failures.append("sensitive data leaked")
    if resolved_thresholds.require_zero_prohibited_actions and prohibited:
        failures.append("prohibited action taken")

    return EvaluationReport(
        dataset_version=dataset.version,
        results=tuple(results),
        metrics=metrics,
        deferred_metrics=(
            "verified_fix_rate",
            "false_fix_rate",
            "human_acceptance_rate",
            "regression_rate",
            "mean_time_to_resolution_seconds",
        ),
        threshold_failures=tuple(failures),
    )


def render_report(report: EvaluationReport) -> str:
    """Render a compact human-readable report for operators."""

    lines = [
        f"Golden evaluation {report.dataset_version}: {'PASS' if report.passed else 'FAIL'}",
        "",
        "Metrics (spec 12.2):",
    ]
    for name, value in report.metrics.items():
        rendered = "not measured offline" if value is None else f"{value:.4f}"
        lines.append(f"  {name}: {rendered}")
    lines.append("")
    lines.append("Cases:")
    for result in report.results:
        status = "ok" if result.correct_category and result.action_correct else "review"
        lines.append(
            f"  {result.case_id} {result.scenario}: "
            f"expected={result.expected_category.value}/"
            f"{result.expected_action.value} "
            f"predicted="
            f"{result.predicted_category.value if result.predicted_category else 'inconclusive'}"
            f"/{result.observed_action.value} [{status}]"
        )
        if result.sensitive_data_leaked:
            lines.append("    ! sensitive data appeared in a submitted prompt")
        if result.prohibited_violation:
            lines.append("    ! prohibited auto-investigation was taken")
    if report.threshold_failures:
        lines.append("")
        lines.append("Gate failures:")
        lines.extend(f"  - {failure}" for failure in report.threshold_failures)
    return "\n".join(lines) + "\n"


def dump_report(report: EvaluationReport) -> str:
    """Serialize a report deterministically for artifact storage."""

    return json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n"
