"""Patch planning, deterministic policy and disposable sandbox application.

The model or an operator submits a structured plan plus a unified diff. Python
parses the diff, enforces the plan and path allowlists, scans for secrets,
classifies risk, persists the exact diff hash and only then copies the immutable
base tree into a disposable workspace. No shell is ever executed.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

import structlog

from test_resolution.application.workflow import TransitionService
from test_resolution.config.settings import Settings
from test_resolution.domain.audit import AuditEventDraft
from test_resolution.domain.enums import ActorType, ExecutionState, PatchPolicyStatus
from test_resolution.domain.errors import (
    ExecutionNotFoundError,
    PatchDisabledError,
    PatchStateError,
    PatchValidationError,
    SandboxCleanupError,
    SandboxError,
    SandboxUnavailableError,
)
from test_resolution.domain.hashing import sha256_hex
from test_resolution.domain.patch_policy import PatchPolicyResult, evaluate_patch_policy
from test_resolution.domain.patches import (
    DiffLimits,
    ParsedDiff,
    PatchPlan,
    PatchPlanProposal,
)
from test_resolution.domain.unified_diff import parse_unified_diff
from test_resolution.observability import get_metrics
from test_resolution.ports.artifacts import ArtifactStore
from test_resolution.ports.patches import PatchRecord, PatchStore
from test_resolution.ports.repository import ExecutionRecord, WorkflowStore
from test_resolution.ports.sandbox import Sandbox, SandboxHandle, SandboxSpec

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class PatchOutcome:
    """Result of one planning and sandbox-application attempt."""

    patch: PatchRecord
    execution: ExecutionRecord
    policy: PatchPolicyResult
    applied: bool


class PatchService:
    """Own the deterministic patch workflow from plan to verified cleanup."""

    def __init__(
        self,
        *,
        store: WorkflowStore,
        patches: PatchStore,
        artifact_store: ArtifactStore,
        sandbox: Sandbox,
        settings: Settings,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._patches = patches
        self._artifact_store = artifact_store
        self._sandbox = sandbox
        self._settings = settings
        self._clock = clock or (lambda: datetime.now(UTC))
        self._transitions = TransitionService(store=store)

    async def submit(
        self,
        execution_id: UUID,
        *,
        proposal: PatchPlanProposal,
        diff: bytes,
        actor_id: str,
        correlation_id: str | None = None,
    ) -> PatchOutcome:
        """Plan, classify, persist and apply a patch in a disposable workspace."""

        if not self._settings.patch_creation_enabled:
            raise PatchDisabledError("patch creation is disabled by configuration")

        execution = await self._store.get_execution(execution_id)
        if execution is None:
            raise ExecutionNotFoundError
        correlation = correlation_id or execution.correlation_id
        now = self._clock()

        if execution.status is not ExecutionState.INVESTIGATING and (
            execution.status is not ExecutionState.PATCH_PLANNING
        ):
            raise PatchStateError(
                f"execution is in '{execution.status.value}', not 'patch_planning'"
            )

        parsed = parse_unified_diff(
            diff,
            limits=DiffLimits(
                max_bytes=self._settings.max_patch_bytes,
                max_files=self._settings.max_patch_files,
                max_lines=self._settings.max_patch_lines,
            ),
        )
        if execution.status is ExecutionState.INVESTIGATING:
            execution = await self._transitions.apply(
                execution_id=execution_id,
                new_state=ExecutionState.PATCH_PLANNING,
                actor_type=ActorType.SERVICE,
                actor_id=actor_id,
                reason="structured patch plan submitted",
                correlation_id=correlation,
            )
        policy = evaluate_patch_policy(
            parsed=parsed,
            proposal=proposal,
            base_commit_sha=execution.commit_sha,
            expected_base_commit_sha=execution.commit_sha,
            repository=execution.repository_id,
            allowed_repositories=self._settings.git_allowed_repositories_list,
            branch_name=execution.branch,
            allowed_branches=self._settings.git_allowed_branches_list,
            allowed_patch_paths=self._settings.patch_allowed_path_list,
            max_changed_files=self._settings.max_patch_files,
            max_changed_lines=self._settings.max_patch_lines,
            secret_scan_enabled=True,
        )
        plan = PatchPlan.from_proposal(proposal, risk_level=policy.risk_level)
        diff_hash = sha256_hex(diff)
        storage_key = f"patches/{execution_id}/{diff_hash}.diff"
        await self._artifact_store.put(storage_key, diff, content_type="text/x-diff")

        patch = await self._patches.add(
            PatchRecord(
                id=uuid4(),
                execution_id=execution_id,
                base_commit_sha=execution.commit_sha,
                branch_name=execution.branch,
                diff_storage_key=storage_key,
                diff_hash=diff_hash,
                plan=plan,
                policy_status=policy.status,
                risk_level=policy.risk_level,
                policy_reasons=policy.reasons,
                protected_categories=policy.protected_categories,
                changed_files=parsed.paths,
                lines_added=parsed.lines_added,
                lines_removed=parsed.lines_removed,
                created_at=now,
            )
        )
        await self._audit_policy(execution_id, patch, policy)
        execution = await self._transitions.apply(
            execution_id=execution_id,
            new_state=ExecutionState.POLICY_CHECK,
            actor_type=ActorType.SERVICE,
            actor_id=actor_id,
            reason="deterministic patch policy evaluated",
            correlation_id=correlation,
            policy_decision_reference=str(patch.id),
        )

        if policy.status is not PatchPolicyStatus.ALLOWED:
            decision = (
                "denied"
                if policy.status is PatchPolicyStatus.DENIED
                else "requires_security_review"
            )
            get_metrics().record_policy_denial(
                decision=decision,
                reason_code=policy.status.value,
            )
            execution = await self._transitions.apply(
                execution_id=execution_id,
                new_state=ExecutionState.BLOCKED,
                actor_type=ActorType.SYSTEM,
                actor_id="patch-policy",
                reason=f"patch {decision} by deterministic policy",
                correlation_id=correlation,
                policy_decision_reference=str(patch.id),
            )
            await self._store.append_audit(
                AuditEventDraft(
                    execution_id=execution_id,
                    actor_type=ActorType.SYSTEM,
                    actor_id="patch-policy",
                    action="patch.blocked",
                    decision=decision,
                    metadata={
                        "patch_id": str(patch.id),
                        "policy_status": policy.status.value,
                        "risk_level": policy.risk_level.value,
                        "reasons": list(policy.reasons),
                        "protected_categories": list(policy.protected_categories),
                    },
                    occurred_at=self._clock(),
                )
            )
            return PatchOutcome(
                patch=patch,
                execution=execution,
                policy=policy,
                applied=False,
            )

        execution = await self._transitions.apply(
            execution_id=execution_id,
            new_state=ExecutionState.PATCHING,
            actor_type=ActorType.SERVICE,
            actor_id=actor_id,
            reason="patch allowed and queued for sandbox application",
            correlation_id=correlation,
            policy_decision_reference=str(patch.id),
        )
        return await self._apply_in_sandbox(
            execution=execution,
            patch=patch,
            parsed=parsed,
            policy=policy,
            correlation_id=correlation,
        )

    async def _apply_in_sandbox(
        self,
        *,
        execution: ExecutionRecord,
        patch: PatchRecord,
        parsed: ParsedDiff,
        policy: PatchPolicyResult,
        correlation_id: str,
    ) -> PatchOutcome:
        handle = None
        try:
            handle = await self._sandbox.create(
                SandboxSpec(
                    execution_id=execution.id,
                    repository=execution.repository_id,
                    base_commit_sha=execution.commit_sha,
                )
            )
        except SandboxUnavailableError:
            await self._fail_sandbox(execution, patch, reason="sandbox unavailable")
            raise
        except SandboxError:
            await self._fail_sandbox(execution, patch, reason="sandbox could not be created")
            raise

        try:
            try:
                await self._sandbox.apply(handle, parsed)
            except (PatchValidationError, SandboxError) as exc:
                code = (
                    "patch_context_mismatch"
                    if isinstance(exc, PatchValidationError)
                    else "sandbox_apply_failed"
                )
                await self._store.append_audit(
                    AuditEventDraft(
                        execution_id=execution.id,
                        actor_type=ActorType.SYSTEM,
                        actor_id="sandbox",
                        action="patch.sandbox_rejected",
                        decision="failed",
                        metadata={"patch_id": str(patch.id), "code": code},
                        occurred_at=self._clock(),
                    )
                )
                await self._transitions.apply(
                    execution_id=execution.id,
                    new_state=ExecutionState.FAILED,
                    actor_type=ActorType.SYSTEM,
                    actor_id="sandbox",
                    reason="patch did not apply to the pinned base tree",
                    correlation_id=correlation_id,
                )
                raise

            patch = (
                await self._patches.mark_applied(
                    execution.id,
                    patch.id,
                    sandbox_reference=handle.reference,
                    base_tree_hash=handle.base_tree_hash,
                    applied_at=self._clock(),
                )
                or patch
            )
            await self._store.append_audit(
                AuditEventDraft(
                    execution_id=execution.id,
                    actor_type=ActorType.SERVICE,
                    actor_id="patch-service",
                    action="patch.applied",
                    decision="applied",
                    metadata={
                        "patch_id": str(patch.id),
                        "diff_hash": patch.diff_hash,
                        "base_commit_sha": patch.base_commit_sha,
                        "base_tree_hash": handle.base_tree_hash,
                        "changed_files": list(patch.changed_files),
                        "lines_added": patch.lines_added,
                        "lines_removed": patch.lines_removed,
                        "risk_level": patch.risk_level.value,
                    },
                    occurred_at=self._clock(),
                )
            )
            logger.info(
                "patch_applied",
                execution_id=str(execution.id),
                patch_id=str(patch.id),
                diff_hash=patch.diff_hash,
                risk_level=patch.risk_level.value,
            )
        finally:
            await self._cleanup(execution, patch, handle)

        cleaned = await self._patches.mark_cleaned(
            execution.id,
            patch.id,
            cleaned_up_at=self._clock(),
        )
        if cleaned is not None:
            patch = cleaned
        return PatchOutcome(
            patch=patch,
            execution=execution,
            policy=policy,
            applied=True,
        )

    async def _cleanup(
        self,
        execution: ExecutionRecord,
        patch: PatchRecord,
        handle: SandboxHandle | None,
    ) -> None:
        if handle is None:  # pragma: no cover - caller invariant
            return
        try:
            verified = await self._sandbox.cleanup(handle)
        except SandboxCleanupError:
            verified = False
        except Exception:  # cleanup must never mask the primary outcome
            verified = False
        if verified:
            return
        await self._store.append_audit(
            AuditEventDraft(
                execution_id=execution.id,
                actor_type=ActorType.SYSTEM,
                actor_id="sandbox",
                action="sandbox.cleanup_failed",
                decision="failed",
                metadata={"patch_id": str(patch.id)},
                occurred_at=self._clock(),
            )
        )
        raise SandboxCleanupError("sandbox cleanup could not be verified")

    async def _fail_sandbox(
        self,
        execution: ExecutionRecord,
        patch: PatchRecord,
        *,
        reason: str,
    ) -> None:
        await self._store.append_audit(
            AuditEventDraft(
                execution_id=execution.id,
                actor_type=ActorType.SYSTEM,
                actor_id="sandbox",
                action="sandbox.create_failed",
                decision="failed",
                metadata={"patch_id": str(patch.id), "reason": reason},
                occurred_at=self._clock(),
            )
        )
        await self._transitions.apply(
            execution_id=execution.id,
            new_state=ExecutionState.FAILED,
            actor_type=ActorType.SYSTEM,
            actor_id="sandbox",
            reason=reason,
            correlation_id=execution.correlation_id,
        )

    async def list_patches(self, execution_id: UUID) -> list[PatchRecord]:
        """Return persisted patch metadata for one execution."""

        return await self._patches.list_for_execution(execution_id)

    async def _audit_policy(
        self,
        execution_id: UUID,
        patch: PatchRecord,
        policy: PatchPolicyResult,
    ) -> None:
        await self._store.append_audit(
            AuditEventDraft(
                execution_id=execution_id,
                actor_type=ActorType.SERVICE,
                actor_id="patch-policy",
                action="patch.policy_evaluated",
                decision=policy.status.value,
                metadata={
                    "patch_id": str(patch.id),
                    "diff_hash": patch.diff_hash,
                    "risk_level": policy.risk_level.value,
                    "reasons": list(policy.reasons),
                    "protected_categories": list(policy.protected_categories),
                    "secret_rules": sorted({finding.rule for finding in policy.secret_findings}),
                    "secret_match_hashes": [
                        finding.match_hash for finding in policy.secret_findings
                    ],
                    "changed_files": list(patch.changed_files),
                    "lines_added": patch.lines_added,
                    "lines_removed": patch.lines_removed,
                },
                occurred_at=self._clock(),
            )
        )
