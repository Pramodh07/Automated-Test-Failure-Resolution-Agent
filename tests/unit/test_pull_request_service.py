"""Pull-request creation, duplicate prevention and evidence rendering tests."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from test_resolution.adapters.git.mock import MockPullRequestProvider
from test_resolution.application.pull_requests import PullRequestService
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import (
    EvidenceClassification,
    EvidenceKind,
    ExecutionState,
    FailureCategory,
    JobStage,
    PatchPolicyStatus,
    PullRequestStatus,
    RedactionStatus,
    RiskLevel,
    ValidationGate,
    ValidationStatus,
)
from test_resolution.domain.errors import (
    PullRequestDisabledError,
    PullRequestProviderError,
    PullRequestStateError,
    PullRequestValidationError,
)
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.hashing import sha256_hex
from test_resolution.domain.patches import PatchPlan, PatchPlanProposal
from test_resolution.ports.evidence import EvidenceRecord
from test_resolution.ports.patches import PatchRecord
from test_resolution.ports.pull_requests import (
    PullRequestProvider,
    PullRequestRecord,
    PullRequestRef,
)
from test_resolution.ports.validation import ValidationRunRecord
from tests.support.fakes import (
    InMemoryEvidenceStore,
    InMemoryPatchStore,
    InMemoryPullRequestStore,
    InMemoryValidationRunStore,
    InMemoryWorkflowStore,
    valid_event_payload,
)

CLOCK = datetime(2026, 1, 1, tzinfo=UTC)
BASE_SHA = "0123456789abcdef0123456789abcdef01234567"
SUITES = [
    {"name": "unit", "argv": ["pytest", "tests"], "gate": "unit_tests"},
    {
        "name": "failing",
        "argv": ["pytest", "tests/test_cart.py"],
        "gate": "previously_failing_test",
    },
    {"name": "regression", "argv": ["pytest", "tests/regression"], "gate": "regression"},
    {"name": "security", "argv": ["pytest", "tests/security"], "gate": "security"},
]


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "app_env": AppEnvironment.TEST,
        "patch_creation_enabled": True,
        "patch_allowed_paths": "src/*,tests/*",
        "git_provider": "mock",
        "git_allowed_repositories": "bank/example-checkout",
        "git_allowed_branches": "feature/*",
        "validation_enabled": True,
        "validation_suites": json.dumps(SUITES),
        "pr_creation_enabled": True,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


class Harness:
    def __init__(self, **settings_overrides: object) -> None:
        self.settings = make_settings(**settings_overrides)
        self.store = InMemoryWorkflowStore()
        self.patches = InMemoryPatchStore()
        self.runs = InMemoryValidationRunStore()
        self.evidence = InMemoryEvidenceStore()
        self.pull_requests = InMemoryPullRequestStore()
        self.mock_provider = MockPullRequestProvider()
        self.provider: PullRequestProvider = self.mock_provider
        self.service = self.build_service()

    def build_service(self) -> PullRequestService:
        return PullRequestService(
            store=self.store,
            patches=self.patches,
            validation_runs=self.runs,
            evidence_store=self.evidence,
            pull_requests=self.pull_requests,
            provider=self.provider,
            settings=self.settings,
            clock=lambda: CLOCK,
        )

    async def seed(
        self,
        status: ExecutionState = ExecutionState.PR_READY,
        *,
        validation_status: ValidationStatus = ValidationStatus.PASSED,
        with_runs: bool = True,
    ) -> tuple[UUID, PatchRecord]:
        event = FailureEvent.model_validate(valid_event_payload())
        result = await self.store.create_execution(
            event=event,
            correlation_id="pr-test",
            actor_id="ci",
            job_stage=JobStage.VALIDATE_EVENT,
            max_attempts=3,
        )
        execution = replace(
            result.execution,
            status=status,
            failure_category=FailureCategory.APPLICATION_BUG,
            confidence=0.93,
        )
        self.store.executions[execution.id] = execution

        diff = b"--- a/src/cart.py\n+++ b/src/cart.py\n@@ -1,1 +1,1 @@\n-value = 1\n+value = 2\n"
        proposal = PatchPlanProposal(
            files_allowed_to_change=("src/cart.py",),
            intended_behavior="Fix the checkout total.",
            evidence_ids=("evidence-1",),
            required_tests=("pytest tests/test_cart.py",),
            declared_risk_level=RiskLevel.LOW,
        )
        patch = PatchRecord(
            id=uuid4(),
            execution_id=execution.id,
            base_commit_sha=BASE_SHA,
            branch_name="feature/checkout-fix",
            diff_storage_key=f"patches/{execution.id}/{sha256_hex(diff)}.diff",
            diff_hash=sha256_hex(diff),
            plan=PatchPlan.from_proposal(proposal, risk_level=RiskLevel.LOW),
            policy_status=PatchPolicyStatus.ALLOWED,
            risk_level=RiskLevel.LOW,
            policy_reasons=(),
            protected_categories=(),
            changed_files=("src/cart.py",),
            lines_added=1,
            lines_removed=1,
            created_at=CLOCK,
            validation_status=validation_status,
            applied_at=CLOCK,
        )
        await self.patches.add(patch)
        if with_runs:
            for suite in SUITES:
                await self.runs.add(
                    ValidationRunRecord(
                        id=uuid4(),
                        execution_id=execution.id,
                        patch_id=patch.id,
                        suite_name=str(suite["name"]),
                        gate=ValidationGate(str(suite["gate"])),
                        mandatory=True,
                        attempt=1,
                        status=validation_status,
                        started_at=CLOCK,
                        completed_at=CLOCK,
                        exit_code=0 if validation_status is ValidationStatus.PASSED else 1,
                        duration_ms=12,
                        output_bytes=20,
                        truncated=False,
                        report_reference="validation/report.log",
                        runner_image_digest="sha256:" + "2" * 64,
                    )
                )
        await self.evidence.add(
            EvidenceRecord(
                id=uuid4(),
                execution_id=execution.id,
                kind=EvidenceKind.PLAYWRIGHT_REPORT,
                storage_key=f"evidence/{execution.id}/report.json",
                content_hash="a" * 64,
                source="ci",
                source_reference="artifact-1",
                mime_type="application/json",
                size_bytes=10,
                redaction_status=RedactionStatus.REDACTED,
                classification=EvidenceClassification.CONFIDENTIAL,
                created_at=CLOCK,
                expires_at=None,
            )
        )
        return execution.id, patch


async def test_validated_patch_creates_one_open_pull_request() -> None:
    harness = Harness()
    execution_id, patch = await harness.seed()

    outcome = await harness.service.create(execution_id)

    assert outcome.created is True
    assert outcome.execution.status is ExecutionState.HUMAN_REVIEW
    assert outcome.execution.pr_reference == outcome.pull_request.url
    assert outcome.pull_request.head_branch == f"agent/test-resolution/{execution_id}"
    assert outcome.pull_request.base_branch == "main"
    assert outcome.pull_request.status.value == "open"
    assert len(outcome.pull_request.body_hash) == 64
    body = outcome.pull_request.body
    assert str(execution_id) in body
    assert "Fix the checkout total." in body
    assert "| unit |" in body
    assert "`pytest tests`" in body
    assert "sha256:" + "2" * 64 in body
    assert "a" * 64 in body
    assert harness.mock_provider.create_calls == 1
    assert harness.store.transitions(execution_id) == ["pr_created", "human_review"]
    assert "pull_request.created" in harness.store.audit_actions(execution_id)
    assert patch.id == outcome.pull_request.patch_id


async def test_open_provider_pull_request_is_adopted_without_duplicate() -> None:
    harness = Harness()
    execution_id, _ = await harness.seed()
    head_branch = f"agent/test-resolution/{execution_id}"
    reference = await harness.mock_provider.create(
        repository="bank/example-checkout",
        base_branch="main",
        head_branch=head_branch,
        title="remote",
        body="remote",
    )

    outcome = await harness.service.create(execution_id)

    assert outcome.created is False
    assert outcome.pull_request.external_id == reference.external_id
    assert harness.mock_provider.create_calls == 1
    assert len(await harness.pull_requests.list_for_execution(execution_id)) == 1
    assert outcome.execution.status is ExecutionState.HUMAN_REVIEW


async def test_repeated_creation_reuses_the_same_pull_request() -> None:
    harness = Harness()
    execution_id, _ = await harness.seed()

    first = await harness.service.create(execution_id)
    second = await harness.service.create(execution_id)

    assert second.created is False
    assert second.pull_request.id == first.pull_request.id
    assert harness.mock_provider.create_calls == 1
    assert len(await harness.pull_requests.list_for_execution(execution_id)) == 1
    assert "pull_request.reused" in harness.store.audit_actions(execution_id)


async def test_failed_validation_never_creates_a_pull_request() -> None:
    harness = Harness()
    execution_id, _ = await harness.seed(
        validation_status=ValidationStatus.FAILED,
        with_runs=False,
    )

    with pytest.raises(PullRequestValidationError):
        await harness.service.create(execution_id)

    assert harness.mock_provider.create_calls == 0
    assert harness.store.executions[execution_id].status is ExecutionState.PR_READY


async def test_mandatory_failure_in_runs_blocks_creation() -> None:
    harness = Harness()
    execution_id, patch = await harness.seed()
    runs = await harness.runs.list_for_patch(execution_id, patch.id)
    failed = replace(runs[0], status=ValidationStatus.FAILED)
    harness.runs.runs = [failed if run.suite_name == runs[0].suite_name else run for run in runs]

    with pytest.raises(PullRequestValidationError):
        await harness.service.create(execution_id)


async def test_wrong_state_and_disabled_creation_fail_closed() -> None:
    harness = Harness()
    execution_id, _ = await harness.seed(ExecutionState.PATCHING)
    with pytest.raises(PullRequestStateError):
        await harness.service.create(execution_id)

    disabled = Harness(pr_creation_enabled=False)
    execution_id, _ = await disabled.seed()
    with pytest.raises(PullRequestDisabledError):
        await disabled.service.create(execution_id)


class FailingProvider:
    @property
    def name(self) -> str:
        return "mock"

    async def find_open(self, *, repository: str, head_branch: str) -> PullRequestRef | None:
        del repository, head_branch
        return None

    async def create(
        self,
        *,
        repository: str,
        base_branch: str,
        head_branch: str,
        title: str,
        body: str,
    ) -> PullRequestRef:
        del repository, base_branch, head_branch, title, body
        msg = "provider exploded"
        raise RuntimeError(msg)


async def test_provider_failure_is_reported_without_state_mutation() -> None:
    harness = Harness()
    harness.provider = FailingProvider()
    harness.service = harness.build_service()
    execution_id, _ = await harness.seed()

    with pytest.raises(PullRequestProviderError):
        await harness.service.create(execution_id)

    assert harness.store.executions[execution_id].status is ExecutionState.PR_READY
    assert harness.store.executions[execution_id].pr_reference is None


async def test_existing_pull_request_is_reconciled_from_a_pr_created_state() -> None:
    harness = Harness()
    execution_id, patch = await harness.seed(ExecutionState.PR_CREATED)
    reference = PullRequestRef(
        external_id="mock-pr-existing",
        number=42,
        url="https://git.example.invalid/bank/example-checkout/pull/42",
    )
    await harness.pull_requests.add(
        PullRequestRecord(
            id=uuid4(),
            execution_id=execution_id,
            patch_id=patch.id,
            provider="mock",
            repository="bank/example-checkout",
            base_branch="main",
            head_branch=f"agent/test-resolution/{execution_id}",
            external_id=reference.external_id,
            number=reference.number,
            url=reference.url,
            title="t",
            body="b",
            body_hash=sha256_hex("b"),
            status=PullRequestStatus.OPEN,
            created_at=CLOCK,
            updated_at=CLOCK,
        )
    )

    outcome = await harness.service.create(execution_id)

    assert outcome.created is False
    assert outcome.execution.status is ExecutionState.HUMAN_REVIEW
    assert harness.mock_provider.create_calls == 0
    assert outcome.pull_request.number == 42
