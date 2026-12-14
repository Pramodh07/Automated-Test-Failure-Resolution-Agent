"""Deterministic validation service and local runner tests."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from test_resolution.adapters.sandbox.local import LocalSandbox
from test_resolution.adapters.validation.local import LocalValidationRunner
from test_resolution.application.validation import ValidationService
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import (
    ExecutionState,
    FailureCategory,
    JobStage,
    PatchPolicyStatus,
    RiskLevel,
    ValidationGate,
    ValidationStatus,
)
from test_resolution.domain.errors import (
    ValidationConfigurationError,
    ValidationDisabledError,
    ValidationIntegrityError,
    ValidationStateError,
)
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.hashing import sha256_hex
from test_resolution.domain.patches import PatchPlan, PatchPlanProposal
from test_resolution.domain.validation import ValidationSuite, ValidationSuiteSet
from test_resolution.ports.patches import PatchRecord
from test_resolution.ports.sandbox import SandboxSpec
from test_resolution.ports.validation import SuiteOutcome, ValidationRunRecord
from tests.support.fakes import (
    FakeValidationRunner,
    InMemoryArtifactStore,
    InMemoryPatchStore,
    InMemoryValidationRunStore,
    InMemoryWorkflowStore,
    valid_event_payload,
)

CLOCK = datetime(2026, 1, 1, tzinfo=UTC)
BASE_SHA = "0123456789abcdef0123456789abcdef01234567"

SUITES = [
    {
        "name": "unit",
        "argv": ["python", "-m", "pytest", "tests"],
        "gate": "unit_tests",
        "mandatory": True,
    },
    {
        "name": "failing",
        "argv": ["python", "-m", "pytest", "tests/test_cart.py"],
        "gate": "previously_failing_test",
        "mandatory": True,
    },
    {
        "name": "regression",
        "argv": ["python", "-m", "pytest", "tests/regression"],
        "gate": "regression",
        "mandatory": True,
    },
    {
        "name": "security",
        "argv": ["python", "-m", "pytest", "tests/security"],
        "gate": "security",
        "mandatory": True,
    },
]


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def make_settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "app_env": AppEnvironment.TEST,
        "patch_allowed_paths": "src/*,tests/*",
        "git_allowed_repositories": "bank/example-checkout",
        "git_allowed_branches": "feature/*",
        "repository_workspace_root": str(tmp_path / "repo"),
        "sandbox_root": str(tmp_path / "sandboxes"),
        "validation_enabled": True,
        "validation_suites": json.dumps(SUITES),
        "max_validation_retries": 1,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def diff_for(path: str = "src/cart.py") -> bytes:
    return (f"--- a/{path}\n+++ b/{path}\n@@ -1,1 +1,1 @@\n-value = 1\n+value = 2\n").encode()


class Harness:
    def __init__(self, tmp_path: Path, **settings_overrides: object) -> None:
        self.settings = make_settings(tmp_path, **settings_overrides)
        self.store = InMemoryWorkflowStore()
        self.patches = InMemoryPatchStore()
        self.runs = InMemoryValidationRunStore()
        self.artifacts = InMemoryArtifactStore()
        self.sandbox = LocalSandbox(settings=self.settings)
        self.runner = FakeValidationRunner()
        self.service = self.build_service()
        self.tmp_path = tmp_path
        write(tmp_path / "repo" / "src" / "cart.py", "value = 1\n")

    def build_service(self) -> ValidationService:
        return ValidationService(
            store=self.store,
            patches=self.patches,
            validation_runs=self.runs,
            artifact_store=self.artifacts,
            sandbox=self.sandbox,
            runner=self.runner,
            settings=self.settings,
            clock=lambda: CLOCK,
        )

    async def seed(self, status: ExecutionState = ExecutionState.PATCHING) -> UUID:
        event = FailureEvent.model_validate(valid_event_payload())
        result = await self.store.create_execution(
            event=event,
            correlation_id="validation-test",
            actor_id="ci",
            job_stage=JobStage.VALIDATE_EVENT,
            max_attempts=3,
        )
        execution = replace(
            result.execution,
            status=status,
            failure_category=FailureCategory.APPLICATION_BUG,
            confidence=0.91,
        )
        self.store.executions[execution.id] = execution

        diff = diff_for()
        key = f"patches/{execution.id}/{sha256_hex(diff)}.diff"
        await self.artifacts.put(key, diff, content_type="text/x-diff")
        proposal = PatchPlanProposal(
            files_allowed_to_change=("src/cart.py",),
            intended_behavior="Fix the checkout total.",
            evidence_ids=("evidence-1",),
            required_tests=("pytest tests/test_cart.py",),
            declared_risk_level=RiskLevel.LOW,
        )
        plan = PatchPlan.from_proposal(proposal, risk_level=RiskLevel.LOW)
        await self.patches.add(self._patch(execution.id, diff, key, plan))
        return execution.id

    def _patch(
        self,
        execution_id: UUID,
        diff: bytes,
        key: str,
        plan: PatchPlan,
    ) -> PatchRecord:
        return PatchRecord(
            id=uuid4(),
            execution_id=execution_id,
            base_commit_sha=BASE_SHA,
            branch_name="feature/checkout-fix",
            diff_storage_key=key,
            diff_hash=sha256_hex(diff),
            plan=plan,
            policy_status=PatchPolicyStatus.ALLOWED,
            risk_level=RiskLevel.LOW,
            policy_reasons=(),
            protected_categories=(),
            changed_files=("src/cart.py",),
            lines_added=1,
            lines_removed=1,
            created_at=CLOCK,
            applied_at=CLOCK,
        )

    async def execution_patch(self, execution_id: UUID) -> PatchRecord:
        patches = await self.patches.list_for_execution(execution_id)
        return patches[-1]


async def test_passing_suites_advance_to_pr_ready_and_clean_up(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    execution_id = await harness.seed()

    outcome = await harness.service.validate(execution_id)

    assert outcome.execution.status is ExecutionState.PR_READY
    assert outcome.report.status is ValidationStatus.PASSED
    assert outcome.patch.validation_status is ValidationStatus.PASSED
    assert len(outcome.report.runs) == 4
    assert all(run.status is ValidationStatus.PASSED for run in outcome.report.runs)
    assert list((tmp_path / "sandboxes").iterdir()) == []

    transitions = harness.store.transitions(execution_id)
    assert transitions == ["validating", "pr_ready"]
    actions = harness.store.audit_actions(execution_id)
    assert actions.count("validation.suite_completed") == 4
    assert "validation.completed" in actions
    assert all(run.report_reference is not None for run in outcome.report.runs)


async def test_failing_mandatory_suite_escalates_without_a_pr(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.runner = FakeValidationRunner(statuses={"regression": ValidationStatus.FAILED})
    harness.service = harness.build_service()
    execution_id = await harness.seed()

    outcome = await harness.service.validate(execution_id)

    assert outcome.execution.status is ExecutionState.NEEDS_HUMAN_REVIEW
    assert outcome.report.status is ValidationStatus.FAILED
    assert outcome.patch.validation_status is ValidationStatus.FAILED
    assert [run.suite_name for run in outcome.report.mandatory_failures] == ["regression"]
    assert list((tmp_path / "sandboxes").iterdir()) == []


async def test_unavailable_sandbox_marks_the_execution_failed(tmp_path: Path) -> None:
    harness = Harness(tmp_path, repository_workspace_root=str(tmp_path / "missing"))
    execution_id = await harness.seed()

    from test_resolution.domain.errors import SandboxUnavailableError

    with pytest.raises(SandboxUnavailableError):
        await harness.service.validate(execution_id)

    assert harness.store.executions[execution_id].status is ExecutionState.FAILED
    assert harness.runner.calls == []
    assert "validation.sandbox_failed" in harness.store.audit_actions(execution_id)


class _NeverCleansUp:
    """Pass-through sandbox whose cleanup is never verifiably successful."""

    def __init__(self, inner: LocalSandbox) -> None:
        self._inner = inner

    async def create(self, spec: SandboxSpec):  # type: ignore[no-untyped-def]
        return await self._inner.create(spec)

    async def apply(self, handle, parsed):
        return await self._inner.apply(handle, parsed)

    async def cleanup(self, handle) -> bool:  # type: ignore[no-untyped-def]
        del handle
        return False

    async def exists(self, handle) -> bool:  # type: ignore[no-untyped-def]
        return await self._inner.exists(handle)


async def test_unverified_cleanup_quarantines_the_execution(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.sandbox = _NeverCleansUp(  # type: ignore[assignment]
        LocalSandbox(settings=harness.settings)
    )
    harness.service = harness.build_service()
    execution_id = await harness.seed()

    from test_resolution.domain.errors import SandboxCleanupError

    with pytest.raises(SandboxCleanupError):
        await harness.service.validate(execution_id)

    assert harness.store.executions[execution_id].status is ExecutionState.FAILED
    assert "sandbox.cleanup_failed" in harness.store.audit_actions(execution_id)
    assert list((tmp_path / "sandboxes").iterdir()) != []


async def test_runner_exception_is_recorded_as_error(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.runner = FakeValidationRunner(fail_suites={"security"})
    harness.service = harness.build_service()
    execution_id = await harness.seed()

    outcome = await harness.service.validate(execution_id)

    assert outcome.execution.status is ExecutionState.NEEDS_HUMAN_REVIEW
    security = next(run for run in outcome.report.runs if run.suite_name == "security")
    assert security.status is ValidationStatus.ERROR
    assert security.report_reference is None


async def test_tampered_diff_is_rejected_before_any_run(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    execution_id = await harness.seed()
    patch = await harness.execution_patch(execution_id)
    await harness.artifacts.put(patch.diff_storage_key, b"tampered\n", content_type="text/x-diff")

    with pytest.raises(ValidationIntegrityError):
        await harness.service.validate(execution_id)

    assert harness.store.executions[execution_id].status is ExecutionState.PATCHING
    assert harness.runner.calls == []


async def test_policy_is_re_evaluated_against_current_configuration(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    execution_id = await harness.seed()
    harness.service = harness.build_service()
    harness.settings = harness.settings.model_copy(update={"patch_allowed_paths": "tests/*"})
    harness.service = ValidationService(
        store=harness.store,
        patches=harness.patches,
        validation_runs=harness.runs,
        artifact_store=harness.artifacts,
        sandbox=harness.sandbox,
        runner=harness.runner,
        settings=harness.settings,
        clock=lambda: CLOCK,
    )

    with pytest.raises(ValidationIntegrityError):
        await harness.service.validate(execution_id)


async def test_retry_budget_is_enforced(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    execution_id = await harness.seed(ExecutionState.VALIDATING)
    patch = await harness.execution_patch(execution_id)
    for attempt in (1, 2):
        await harness.runs.add(_run(execution_id, patch.id, attempt))

    with pytest.raises(ValidationStateError, match="retry budget"):
        await harness.service.validate(execution_id)


async def test_ready_execution_replays_the_persisted_report(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    execution_id = await harness.seed()
    first = await harness.service.validate(execution_id)

    replayed = await harness.service.validate(execution_id)

    assert replayed.report.status is ValidationStatus.PASSED
    assert len(harness.runner.calls) == len(first.report.runs)
    assert harness.store.executions[execution_id].status is ExecutionState.PR_READY


async def test_read_report_is_side_effect_free(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    execution_id = await harness.seed()
    await harness.service.validate(execution_id)
    calls = len(harness.runner.calls)

    report = await harness.service.read_report(execution_id)

    assert report.report.status is ValidationStatus.PASSED
    assert len(harness.runner.calls) == calls


async def test_disabled_and_unconfigured_validation_fail_closed(tmp_path: Path) -> None:
    harness = Harness(tmp_path, validation_enabled=False)
    execution_id = await harness.seed()
    with pytest.raises(ValidationDisabledError):
        await harness.service.validate(execution_id)

    harness = Harness(tmp_path / "missing")
    harness.settings = harness.settings.model_copy(update={"validation_suites": ""})
    harness.service = ValidationService(
        store=harness.store,
        patches=harness.patches,
        validation_runs=harness.runs,
        artifact_store=harness.artifacts,
        sandbox=harness.sandbox,
        runner=harness.runner,
        settings=harness.settings,
        clock=lambda: CLOCK,
    )
    execution_id = await harness.seed()
    with pytest.raises(ValidationConfigurationError):
        await harness.service.validate(execution_id)


def test_validation_requires_every_mandatory_gate(tmp_path: Path) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="required gate"):
        Settings(
            _env_file=None,
            app_env=AppEnvironment.TEST,
            validation_enabled=True,
            validation_suites=json.dumps(SUITES[:1]),
            repository_workspace_root=str(tmp_path / "repo"),
        )


def test_suite_set_rejects_duplicate_names_and_unsafe_argv() -> None:
    with pytest.raises(ValueError, match="unique"):
        ValidationSuiteSet(
            suites=(
                ValidationSuite(
                    name="unit",
                    argv=("pytest",),
                    gate=ValidationGate.UNIT_TESTS,
                ),
                ValidationSuite(
                    name="unit",
                    argv=("pytest",),
                    gate=ValidationGate.SECURITY,
                ),
            )
        )
    with pytest.raises(ValueError, match="executable"):
        ValidationSuite(name="bad", argv=("-x", "value"))


def test_overall_status_is_inconclusive_when_empty() -> None:
    from test_resolution.domain.validation import overall_validation_status

    assert overall_validation_status([]) is ValidationStatus.INCONCLUSIVE


def test_overall_status_prefers_failure_then_inconclusive() -> None:
    from test_resolution.domain.validation import overall_validation_status

    assert (
        overall_validation_status(
            [ValidationStatus.PASSED, ValidationStatus.FAILED, ValidationStatus.INCONCLUSIVE]
        )
        is ValidationStatus.FAILED
    )
    assert (
        overall_validation_status([ValidationStatus.PASSED, ValidationStatus.RUNNING])
        is ValidationStatus.INCONCLUSIVE
    )
    assert (
        overall_validation_status([ValidationStatus.PASSED, ValidationStatus.PASSED])
        is ValidationStatus.PASSED
    )


def test_missing_mandatory_gates_are_reported() -> None:
    suite_set = ValidationSuiteSet(
        suites=(
            ValidationSuite(
                name="unit",
                argv=("pytest",),
                gate=ValidationGate.UNIT_TESTS,
            ),
        )
    )
    missing = suite_set.missing_mandatory_gates
    assert ValidationGate.SECURITY in missing
    assert ValidationGate.REGRESSION in missing
    assert ValidationGate.PREVIOUSLY_FAILING_TEST in missing
    assert ValidationGate.UNIT_TESTS not in missing


def test_parse_validation_suites_fails_closed() -> None:
    from test_resolution.domain.validation import parse_validation_suites

    with pytest.raises(ValueError, match="valid JSON"):
        parse_validation_suites("{not json")
    with pytest.raises(ValueError, match="JSON array"):
        parse_validation_suites('"pytest -x"')
    with pytest.raises(ValueError, match="non-empty JSON array"):
        parse_validation_suites("   ")


def test_suite_set_sorts_by_reviewed_gate_order() -> None:
    suite_set = ValidationSuiteSet(
        suites=(
            ValidationSuite(
                name="security",
                argv=("pytest",),
                gate=ValidationGate.SECURITY,
            ),
            ValidationSuite(
                name="unit",
                argv=("pytest",),
                gate=ValidationGate.UNIT_TESTS,
            ),
            ValidationSuite(
                name="regression",
                argv=("pytest",),
                gate=ValidationGate.REGRESSION,
            ),
        )
    )
    assert [suite.name for suite in suite_set.sorted_for_execution()] == [
        "unit",
        "regression",
        "security",
    ]


def _run(execution_id: UUID, patch_id: UUID, attempt: int) -> ValidationRunRecord:
    return ValidationRunRecord(
        id=uuid4(),
        execution_id=execution_id,
        patch_id=patch_id,
        suite_name=f"unit-{attempt}",
        gate=ValidationGate.UNIT_TESTS,
        mandatory=True,
        attempt=attempt,
        status=ValidationStatus.FAILED,
        started_at=CLOCK,
        completed_at=CLOCK,
        exit_code=1,
        duration_ms=1,
        output_bytes=1,
        truncated=False,
        report_reference=None,
        runner_image_digest=None,
    )


class RunnerHarness:
    def __init__(self, tmp_path: Path, *, timeout: float = 30.0) -> None:
        self.settings = make_settings(tmp_path)
        self.sandbox = LocalSandbox(settings=self.settings)
        self.artifacts = InMemoryArtifactStore()
        self.runner = LocalValidationRunner(
            settings=self.settings,
            artifact_store=self.artifacts,
        )
        self.timeout = timeout
        write(tmp_path / "repo" / "src" / "cart.py", "value = 1\n")

    async def run(
        self,
        argv: tuple[str, ...],
        *,
        timeout_seconds: float | None = None,
    ) -> SuiteOutcome:
        handle = await self.sandbox.create(
            SandboxSpec(
                execution_id=uuid4(),
                repository="bank/example-checkout",
                base_commit_sha=BASE_SHA,
            )
        )
        try:
            suite = ValidationSuite(
                name="unit",
                argv=argv,
                gate=ValidationGate.UNIT_TESTS,
                timeout_seconds=timeout_seconds or self.timeout,
            )
            return await self.runner.run(
                handle,
                suite,
                execution_id=uuid4(),
                patch_id=uuid4(),
                attempt=1,
            )
        finally:
            await self.sandbox.cleanup(handle)


async def test_local_runner_passes_and_stores_a_redacted_report(tmp_path: Path) -> None:
    harness = RunnerHarness(tmp_path)
    outcome = await harness.run((sys.executable, "-c", "print('password=supersecret123')"))

    assert outcome.status is ValidationStatus.PASSED
    assert outcome.exit_code == 0
    assert outcome.report_reference is not None
    stored = await harness.artifacts.get(outcome.report_reference)
    assert stored is not None
    assert b"supersecret123" not in stored
    assert b"REDACTED" in stored


async def test_local_runner_reports_failure_and_timeout(tmp_path: Path) -> None:
    harness = RunnerHarness(tmp_path, timeout=1.0)
    failed = await harness.run((sys.executable, "-c", "raise SystemExit(3)"))
    timed_out = await harness.run(
        (sys.executable, "-c", "import time; time.sleep(5)"),
        timeout_seconds=1.0,
    )

    assert failed.status is ValidationStatus.FAILED
    assert failed.exit_code == 3
    assert timed_out.status is ValidationStatus.INCONCLUSIVE
    assert timed_out.truncated is True


async def test_local_runner_missing_executable_is_an_error(tmp_path: Path) -> None:
    harness = RunnerHarness(tmp_path)

    outcome = await harness.run(("definitely-not-a-real-executable-xyz",))

    assert outcome.status is ValidationStatus.ERROR
    assert outcome.exit_code is None
