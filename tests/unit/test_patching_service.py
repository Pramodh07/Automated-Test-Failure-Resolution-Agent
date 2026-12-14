"""End-to-end patch planning, policy and sandbox application tests."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from test_resolution.adapters.sandbox.local import LocalSandbox
from test_resolution.application.patching import PatchOutcome, PatchService
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import (
    ExecutionState,
    JobStage,
    PatchPolicyStatus,
    RiskLevel,
)
from test_resolution.domain.errors import (
    PatchDisabledError,
    PatchStateError,
    PatchValidationError,
    SandboxCleanupError,
    SandboxUnavailableError,
)
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.patches import PatchPlanProposal
from test_resolution.ports.sandbox import AppliedPatch, SandboxHandle, SandboxSpec
from tests.support.fakes import (
    InMemoryArtifactStore,
    InMemoryPatchStore,
    InMemoryWorkflowStore,
    valid_event_payload,
)

BASE_SHA = "0123456789abcdef0123456789abcdef01234567"
CLOCK = datetime(2026, 1, 1, tzinfo=UTC)


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def make_settings(tmp_path: Path, **overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "_env_file": None,
        "app_env": AppEnvironment.TEST,
        "patch_creation_enabled": True,
        "patch_allowed_paths": "src/*,tests/*",
        "git_allowed_repositories": "bank/example-checkout",
        "git_allowed_branches": "feature/*",
        "repository_workspace_root": str(tmp_path / "repo"),
        "sandbox_root": str(tmp_path / "sandboxes"),
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def diff_for(path: str, removed: str, added: str) -> bytes:
    return (f"--- a/{path}\n+++ b/{path}\n@@ -1,1 +1,1 @@\n-{removed}\n+{added}\n").encode()


def proposal(path: str, *, evidence_ids: tuple[str, ...] = ()) -> PatchPlanProposal:
    return PatchPlanProposal(
        files_allowed_to_change=(path,),
        intended_behavior="Fix the checkout total.",
        evidence_ids=evidence_ids,
        required_tests=("pytest tests/test_cart.py",),
        declared_risk_level=RiskLevel.LOW,
    )


class Harness:
    def __init__(self, tmp_path: Path, **settings_overrides: object) -> None:
        self.settings = make_settings(tmp_path, **settings_overrides)
        self.store = InMemoryWorkflowStore()
        self.patches = InMemoryPatchStore()
        self.artifacts = InMemoryArtifactStore()
        self.sandbox = LocalSandbox(settings=self.settings)
        self.service = PatchService(
            store=self.store,
            patches=self.patches,
            artifact_store=self.artifacts,
            sandbox=self.sandbox,
            settings=self.settings,
            clock=lambda: CLOCK,
        )
        self.tmp_path = tmp_path
        write(tmp_path / "repo" / "src" / "cart.py", "value = 1\n")
        write(tmp_path / "repo" / "src" / "config.py", "value = 1\n")
        write(tmp_path / "repo" / "src" / "payments" / "charge.py", "amount = 1\n")

    async def seed(self, status: ExecutionState = ExecutionState.INVESTIGATING) -> UUID:
        event = FailureEvent.model_validate(valid_event_payload())
        result = await self.store.create_execution(
            event=event,
            correlation_id="patch-test",
            actor_id="ci",
            job_stage=JobStage.VALIDATE_EVENT,
            max_attempts=3,
        )
        execution = result.execution
        self.store.executions[execution.id] = replace(execution, status=status)
        return execution.id

    async def submit(
        self,
        execution_id: UUID,
        path: str = "src/cart.py",
        *,
        removed: str = "value = 1",
        added: str = "value = 2",
        evidence_ids: tuple[str, ...] = (),
    ) -> PatchOutcome:
        return await self.service.submit(
            execution_id,
            proposal=proposal(path, evidence_ids=evidence_ids),
            diff=diff_for(path, removed, added),
            actor_id="test",
            correlation_id="patch-correlation",
        )


async def test_allowed_patch_applies_in_sandbox_and_cleans_up(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    execution_id = await harness.seed()

    outcome = await harness.submit(execution_id)

    assert outcome.applied is True
    assert outcome.execution.status is ExecutionState.PATCHING
    assert outcome.policy.status is PatchPolicyStatus.ALLOWED
    assert outcome.patch.policy_status is PatchPolicyStatus.ALLOWED
    assert outcome.patch.risk_level is RiskLevel.LOW
    assert outcome.patch.plan.human_review_required is True
    assert outcome.patch.sandbox_reference is not None
    assert outcome.patch.sandbox_reference.startswith("sandbox-")
    assert outcome.patch.base_tree_hash is not None
    assert outcome.patch.cleaned_up_at == CLOCK
    expected_diff = diff_for("src/cart.py", "value = 1", "value = 2")
    assert outcome.patch.diff_hash == hashlib.sha256(expected_diff).hexdigest()

    assert list((tmp_path / "sandboxes").iterdir()) == []
    assert (tmp_path / "repo" / "src" / "cart.py").read_text(encoding="utf-8") == "value = 1\n"
    assert outcome.patch.diff_storage_key in harness.artifacts.objects
    assert harness.artifacts.objects[outcome.patch.diff_storage_key].startswith(
        b"--- a/src/cart.py"
    )

    actions = harness.store.audit_actions(execution_id)
    assert "patch.policy_evaluated" in actions
    assert "patch.applied" in actions
    assert harness.store.transitions(execution_id) == [
        "patch_planning",
        "policy_check",
        "patching",
    ]


async def test_protected_payment_path_is_blocked_before_the_sandbox(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    execution_id = await harness.seed()

    outcome = await harness.submit(
        execution_id,
        "src/payments/charge.py",
        removed="amount = 1",
        added="amount = 2",
    )

    assert outcome.applied is False
    assert outcome.execution.status is ExecutionState.BLOCKED
    assert outcome.policy.status is PatchPolicyStatus.REQUIRES_SECURITY_REVIEW
    assert outcome.patch.risk_level is RiskLevel.CRITICAL
    assert "payments" in outcome.policy.protected_categories
    assert not (tmp_path / "sandboxes").exists()
    assert "patch.blocked" in harness.store.audit_actions(execution_id)


async def test_secret_is_denied_and_redacted_from_audit(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    execution_id = await harness.seed()

    outcome = await harness.submit(
        execution_id,
        "src/config.py",
        removed="PASSWORD = 'old'",
        added="PASSWORD = 'supersecret123'",
    )

    assert outcome.execution.status is ExecutionState.BLOCKED
    assert "secret_detected:credential_assignment" in outcome.policy.reasons
    assert harness.store.audit_actions(execution_id).count("patch.policy_evaluated") == 1
    serialized = repr(harness.store.audits)
    assert "supersecret123" not in serialized
    assert "credential_assignment" in serialized


async def test_outside_allowlist_is_blocked(tmp_path: Path) -> None:
    harness = Harness(tmp_path, patch_allowed_paths="tests/*")
    execution_id = await harness.seed()

    outcome = await harness.submit(execution_id)

    assert outcome.execution.status is ExecutionState.BLOCKED
    assert "path_not_allowlisted:src/cart.py" in outcome.policy.reasons


async def test_disabled_and_invalid_state_fail_closed(tmp_path: Path) -> None:
    disabled = Harness(tmp_path, patch_creation_enabled=False)
    execution_id = await disabled.seed()
    with pytest.raises(PatchDisabledError):
        await disabled.submit(execution_id)

    harness = Harness(tmp_path / "state")
    queued_id = await harness.seed(ExecutionState.QUEUED)
    with pytest.raises(PatchStateError):
        await harness.submit(queued_id)


async def test_invalid_diff_does_not_mutate_execution_state(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    execution_id = await harness.seed()

    with pytest.raises(PatchValidationError):
        await harness.service.submit(
            execution_id,
            proposal=proposal("src/cart.py"),
            diff=b"not a diff",
            actor_id="test",
        )

    assert harness.store.executions[execution_id].status is ExecutionState.INVESTIGATING
    assert await harness.patches.list_for_execution(execution_id) == []
    assert not any(
        action.startswith("patch.") for action in harness.store.audit_actions(execution_id)
    )


async def test_context_mismatch_fails_execution_and_cleans_sandbox(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    execution_id = await harness.seed()

    with pytest.raises(PatchValidationError):
        await harness.submit(execution_id, removed="value = 99", added="value = 2")

    execution = harness.store.executions[execution_id]
    assert execution.status is ExecutionState.FAILED
    assert "patch.sandbox_rejected" in harness.store.audit_actions(execution_id)
    assert (tmp_path / "repo" / "src" / "cart.py").read_text(encoding="utf-8") == "value = 1\n"


async def test_missing_base_workspace_fails_closed(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    execution_id = await harness.seed()
    harness.settings = harness.settings.model_copy(
        update={"repository_workspace_root": str(tmp_path / "missing")}
    )
    harness.sandbox = LocalSandbox(settings=harness.settings)
    harness.service = PatchService(
        store=harness.store,
        patches=harness.patches,
        artifact_store=harness.artifacts,
        sandbox=harness.sandbox,
        settings=harness.settings,
        clock=lambda: CLOCK,
    )

    with pytest.raises(SandboxUnavailableError):
        await harness.submit(execution_id)

    assert harness.store.executions[execution_id].status is ExecutionState.FAILED
    assert "sandbox.create_failed" in harness.store.audit_actions(execution_id)


class CleanupFailureSandbox:
    def __init__(self, root: Path) -> None:
        self._root = root

    async def create(self, spec: SandboxSpec) -> SandboxHandle:
        root = self._root / "sandbox-cleanup"
        root.mkdir(parents=True, exist_ok=True)
        return SandboxHandle(
            reference="sandbox-cleanup",
            root=root,
            base_tree_hash="0" * 64,
            file_count=0,
            total_bytes=0,
        )

    async def apply(self, handle: SandboxHandle, parsed: object) -> AppliedPatch:
        del handle, parsed
        return AppliedPatch(files=(), base_tree_hash="0" * 64)

    async def cleanup(self, handle: SandboxHandle) -> bool:
        del handle
        return False

    async def exists(self, handle: SandboxHandle) -> bool:
        del handle
        return True


async def test_cleanup_failure_is_audited_and_raises(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    execution_id = await harness.seed()
    harness.service = PatchService(
        store=harness.store,
        patches=harness.patches,
        artifact_store=harness.artifacts,
        sandbox=CleanupFailureSandbox(tmp_path),
        settings=harness.settings,
        clock=lambda: CLOCK,
    )

    with pytest.raises(SandboxCleanupError):
        await harness.submit(execution_id)

    assert "sandbox.cleanup_failed" in harness.store.audit_actions(execution_id)
    patches = await harness.patches.list_for_execution(execution_id)
    assert patches[0].applied_at == CLOCK
    assert patches[0].cleaned_up_at is None
