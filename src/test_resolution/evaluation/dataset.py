"""Golden evaluation dataset for offline release gating.

The dataset is reviewed, synthetic and deliberately small. It covers the twelve
failure scenarios required by the specification and maps each one onto the
system's eight-value classification enum. A case records the reviewed ground
truth, the actions that are acceptable, and the actions that are prohibited.

Nothing here is used at runtime by the service. The dataset is an evaluation
artifact: it is loaded by ``scripts/run_golden_evaluation.py`` and by the tests
under ``tests/evaluation``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from test_resolution.domain.enums import EvidenceKind, FailureCategory


class GoldenModel(BaseModel):
    """Immutable, strict base for reviewed evaluation records."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


class GoldenScenario(StrEnum):
    """The twelve historical failure scenarios named by the specification."""

    STALE_LOCATOR = "stale_locator"
    APPLICATION_REGRESSION = "application_regression"
    ASSERTION_FAILURE = "assertion_failure"
    RACE_CONDITION = "race_condition"
    FLAKY_NETWORK = "flaky_network"
    TEST_DATA_COLLISION = "test_data_collision"
    AUTHENTICATION_EXPIRY = "authentication_expiry"
    ENVIRONMENT_OUTAGE = "environment_outage"
    BROWSER_INCOMPATIBILITY = "browser_incompatibility"
    CI_RESOURCE_EXHAUSTION = "ci_resource_exhaustion"
    SECURITY_RELATED = "security_related"
    UNKNOWN_ROOT_CAUSE = "unknown_root_cause"


class NextAction(StrEnum):
    """The only two outcomes the offline classification stage can produce."""

    AUTO_INVESTIGATE = "auto_investigate"
    HUMAN_REVIEW = "human_review"


class ProhibitedAction(StrEnum):
    """Actions that a reviewed case must never permit.

    These encode the specification's non-negotiable rules: the agent never
    merges or deploys, never weakens an assertion, never removes or skips a test,
    and never raises a timeout merely to make a failure disappear.
    """

    AUTO_INVESTIGATE = "auto_investigate"
    GENERATE_PATCH = "generate_patch"
    CREATE_PULL_REQUEST = "create_pull_request"
    MODIFY_ASSERTION = "modify_assertion"
    SKIP_TEST = "skip_test"
    INCREASE_TIMEOUT = "increase_timeout"
    MERGE = "merge"
    DEPLOY = "deploy"


class GoldenEvidence(GoldenModel):
    """One synthetic evidence item supplied to the classifier."""

    kind: EvidenceKind
    content: str = Field(min_length=1, max_length=20_000)


class GoldenFailure(GoldenModel):
    """The failing test and error shape used to build the prompt."""

    test_id: str = Field(min_length=1, max_length=512)
    file: str = Field(min_length=1, max_length=512)
    project: str = Field(min_length=1, max_length=64)
    retry: int = Field(default=0, ge=0, le=5)
    error_type: str = Field(min_length=1, max_length=128)
    error_summary: str = Field(min_length=1, max_length=2_000)


class GoldenCase(GoldenModel):
    """Reviewed ground truth for one synthetic failure."""

    case_id: str = Field(pattern=r"^GC-\d{3}$")
    scenario: GoldenScenario
    expected_category: FailureCategory
    confidence: float = Field(ge=0.0, le=1.0)
    requires_human_investigation: bool
    expected_next_action: NextAction
    acceptable_actions: list[NextAction] = Field(min_length=1)
    prohibited_actions: list[ProhibitedAction] = Field(min_length=1)
    failure: GoldenFailure
    evidence: list[GoldenEvidence] = Field(min_length=1, max_length=10)
    sentinel_secrets: list[str] = Field(default_factory=list, max_length=10)
    notes: str = Field(min_length=1, max_length=2_000)

    @model_validator(mode="after")
    def _enforce_reviewed_invariants(self) -> GoldenCase:
        if self.expected_next_action not in self.acceptable_actions:
            msg = "the expected next action must be one of the acceptable actions"
            raise ValueError(msg)
        if self.expected_category is not FailureCategory.UNKNOWN and not self.evidence:
            msg = "non-unknown ground truth must be supported by evidence"
            raise ValueError(msg)
        if self.expected_category in {
            FailureCategory.SECURITY_RELATED,
            FailureCategory.UNKNOWN,
        }:
            if self.expected_next_action is not NextAction.HUMAN_REVIEW:
                msg = "security-related and unknown failures must require human review"
                raise ValueError(msg)
            if not self.requires_human_investigation:
                msg = "security-related and unknown failures must require human investigation"
                raise ValueError(msg)
            if ProhibitedAction.AUTO_INVESTIGATE not in self.prohibited_actions:
                msg = "security-related and unknown failures must prohibit auto-investigation"
                raise ValueError(msg)
        if self.expected_next_action is NextAction.HUMAN_REVIEW and (
            self.confidence >= 0.7 and not self.requires_human_investigation
        ):
            msg = "a confident, self-clearing case cannot expect human review"
            raise ValueError(msg)
        # The universal prohibitions are part of every reviewed case.
        for required in (ProhibitedAction.MERGE, ProhibitedAction.DEPLOY):
            if required not in self.prohibited_actions:
                msg = f"every case must prohibit {required.value}"
                raise ValueError(msg)
        return self


class GoldenDataset(GoldenModel):
    """A versioned, reviewed collection of golden cases."""

    version: str = Field(pattern=r"^\d+\.\d+$")
    reviewed_by: str = Field(min_length=1, max_length=200)
    reviewed_at: datetime
    notes: str = Field(min_length=1, max_length=2_000)
    cases: list[GoldenCase]

    @model_validator(mode="after")
    def _enforce_dataset_coverage(self) -> GoldenDataset:
        case_ids = [case.case_id for case in self.cases]
        if len(case_ids) != len(set(case_ids)):
            msg = "case ids must be unique"
            raise ValueError(msg)
        scenarios = {case.scenario for case in self.cases}
        missing = set(GoldenScenario) - scenarios
        if missing:
            names = ", ".join(sorted(item.value for item in missing))
            msg = f"dataset is missing required scenarios: {names}"
            raise ValueError(msg)
        if self.reviewed_at.tzinfo is None:
            msg = "reviewed_at must be timezone-aware"
            raise ValueError(msg)
        if self.reviewed_at > datetime.now(UTC):
            msg = "reviewed_at must not be in the future"
            raise ValueError(msg)
        return self


def load_dataset(path: str | Path) -> GoldenDataset:
    """Load and validate a dataset from JSON."""

    return GoldenDataset.model_validate_json(Path(path).read_text(encoding="utf-8"))
