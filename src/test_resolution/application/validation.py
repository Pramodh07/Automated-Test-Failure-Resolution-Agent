"""Deterministic validation of a patch in an isolated disposable sandbox.

Validation is configuration-driven and server-owned. The service re-verifies the
stored diff hash, re-runs deterministic policy and then executes only the reviewed
suite plan. A mandatory suite that fails, times out or cannot run blocks PR
creation and escalates to human review. No model output participates in the
pass/fail decision.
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
from test_resolution.domain.enums import (
    ActorType,
    ExecutionState,
    PatchPolicyStatus,
    ValidationGate,
    ValidationStatus,
)
from test_resolution.domain.errors import (
    ExecutionNotFoundError,
    PatchValidationError,
    SandboxCleanupError,
    SandboxError,
    SandboxUnavailableError,
    ValidationConfigurationError,
    ValidationDisabledError,
    ValidationIntegrityError,
    ValidationStateError,
)
from test_resolution.domain.hashing import sha256_hex
from test_resolution.domain.patch_policy import evaluate_patch_policy
from test_resolution.domain.patches import DiffLimits, ParsedDiff, PatchPlanProposal
from test_resolution.domain.unified_diff import parse_unified_diff
from test_resolution.domain.validation import ValidationSuite, overall_validation_status
from test_resolution.observability import get_metrics, span
from test_resolution.ports.artifacts import ArtifactStore
from test_resolution.ports.patches import PatchRecord, PatchStore
from test_resolution.ports.repository import ExecutionRecord, WorkflowStore
from test_resolution.ports.sandbox import Sandbox, SandboxHandle, SandboxSpec
from test_resolution.ports.validation import (
    SuiteOutcome,
    ValidationRunner,
    ValidationRunRecord,
    ValidationRunStore,
)

logger = structlog.get_logger(__name__)

_ACTION_STARTED = "validation.started"
_ACTION_SUITE = "validation.suite_completed"
_ACTION_COMPLETED = "validation.completed"
_ACTION_INTEGRITY = "validation.integrity_failed"
_ACTION_SANDBOX = "validation.sandbox_failed"


@dataclass(frozen=True, slots=True)
class ValidationReport:
    """Immutable outcome of one validation attempt."""

    execution_id: UUID
    patch_id: UUID
    attempt: int
    status: ValidationStatus
    runs: tuple[ValidationRunRecord, ...]
    started_at: datetime
    completed_at: datetime

    @property
    def mandatory_failures(self) -> tuple[ValidationRunRecord, ...]:
        return tuple(
            run for run in self.runs if run.mandatory and run.status is not ValidationStatus.PASSED
        )


@dataclass(frozen=True, slots=True)
class ValidationOutcome:
    execution: ExecutionRecord
    patch: PatchRecord
    report: ValidationReport


class ValidationService:
    """Run the reviewed validation plan and persist every result."""

    def __init__(
        self,
        *,
        store: WorkflowStore,
        patches: PatchStore,
        validation_runs: ValidationRunStore,
        artifact_store: ArtifactStore,
        sandbox: Sandbox,
        runner: ValidationRunner,
        settings: Settings,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._patches = patches
        self._runs = validation_runs
        self._artifact_store = artifact_store
        self._sandbox = sandbox
        self._runner = runner
        self._settings = settings
        self._clock = clock or (lambda: datetime.now(UTC))
        self._transitions = TransitionService(store=store)

    async def validate(
        self,
        execution_id: UUID,
        *,
        patch_id: UUID | None = None,
        actor_id: str = "validation-service",
        correlation_id: str | None = None,
    ) -> ValidationOutcome:
        if not self._settings.validation_enabled:
            raise ValidationDisabledError("validation is disabled by configuration")
        suite_set = self._settings.validation_suite_set
        if suite_set is None or suite_set.missing_mandatory_gates:
            raise ValidationConfigurationError(
                "the approved validation suite plan is missing or does not cover required gates"
            )

        execution = await self._store.get_execution(execution_id)
        if execution is None:
            raise ExecutionNotFoundError
        correlation = correlation_id or execution.correlation_id

        patch = await self._select_patch(execution_id, patch_id)
        if execution.status is ExecutionState.PR_READY:
            return await self._replay_passed(execution, patch)
        if execution.status is not ExecutionState.PATCHING and (
            execution.status is not ExecutionState.VALIDATING
        ):
            raise ValidationStateError(
                f"execution is in '{execution.status.value}', not 'patching'"
            )

        if patch.policy_status is not PatchPolicyStatus.ALLOWED:
            raise ValidationStateError("only an allowed patch can be validated")
        if patch.applied_at is None:
            raise ValidationStateError("the patch has not been applied in a disposable sandbox")
        if patch.base_commit_sha != execution.commit_sha:
            raise ValidationIntegrityError("the patch base commit no longer matches the execution")

        _diff, parsed = await self._load_verified_diff(patch)
        await self._reverify_policy(execution, patch, parsed)

        attempt = await self._runs.max_attempt(execution_id, patch.id) + 1
        if attempt > self._settings.max_validation_retries + 1:
            raise ValidationStateError("the validation retry budget is exhausted")

        started_at = self._clock()
        if execution.status is ExecutionState.PATCHING:
            execution = await self._transitions.apply(
                execution_id=execution_id,
                new_state=ExecutionState.VALIDATING,
                actor_type=ActorType.SERVICE,
                actor_id=actor_id,
                reason="validated patch accepted for deterministic validation",
                correlation_id=correlation,
                policy_decision_reference=str(patch.id),
            )

        await self._store.append_audit(
            AuditEventDraft(
                execution_id=execution_id,
                actor_type=ActorType.SERVICE,
                actor_id=actor_id,
                action=_ACTION_STARTED,
                decision="started",
                metadata={
                    "patch_id": str(patch.id),
                    "attempt": attempt,
                    "diff_hash": patch.diff_hash,
                    "suite_plan_hash": sha256_hex(self._settings.validation_suites.encode()),
                    "suite_names": [suite.name for suite in suite_set.suites],
                },
                occurred_at=started_at,
            )
        )

        runs: list[ValidationRunRecord] = []
        handle: SandboxHandle | None = None
        try:
            try:
                handle = await self._sandbox.create(
                    SandboxSpec(
                        execution_id=execution.id,
                        repository=execution.repository_id,
                        base_commit_sha=execution.commit_sha,
                    )
                )
                await self._sandbox.apply(handle, parsed)
            except (SandboxUnavailableError, SandboxError, PatchValidationError) as exc:
                await self._record_hard_failure(
                    execution_id=execution.id,
                    patch=patch,
                    action=_ACTION_SANDBOX,
                    code=_error_code(exc),
                    correlation_id=correlation,
                )
                raise

            for suite in suite_set.sorted_for_execution():
                runs.append(
                    await self._execute_suite(
                        execution=execution,
                        patch=patch,
                        handle=handle,
                        suite=suite,
                        attempt=attempt,
                    )
                )
        finally:
            if handle is not None:
                await self._cleanup(execution, patch, handle, correlation)

        completed_at = self._clock()
        mandatory_statuses = [run.status for run in runs if run.mandatory]
        overall = (
            overall_validation_status(mandatory_statuses)
            if mandatory_statuses
            else ValidationStatus.INCONCLUSIVE
        )
        if overall is ValidationStatus.PASSED:
            get_metrics().record_verified_resolution()
        else:
            for run in runs:
                if (
                    run.gate is ValidationGate.REGRESSION
                    and run.status is not ValidationStatus.PASSED
                ):
                    get_metrics().record_regression_incident(gate=run.gate.value)
                    break

        updated_patch = (
            await self._patches.set_validation_status(
                execution_id,
                patch.id,
                status=overall,
            )
            or patch
        )
        report = ValidationReport(
            execution_id=execution_id,
            patch_id=patch.id,
            attempt=attempt,
            status=overall,
            runs=tuple(runs),
            started_at=started_at,
            completed_at=completed_at,
        )
        await self._store.append_audit(
            AuditEventDraft(
                execution_id=execution_id,
                actor_type=ActorType.SERVICE,
                actor_id=actor_id,
                action=_ACTION_COMPLETED,
                decision=overall.value,
                metadata={
                    "patch_id": str(patch.id),
                    "attempt": attempt,
                    "status": overall.value,
                    "mandatory_failures": [run.suite_name for run in report.mandatory_failures],
                    "suites": [
                        {
                            "name": run.suite_name,
                            "gate": run.gate.value,
                            "mandatory": run.mandatory,
                            "status": run.status.value,
                            "duration_ms": run.duration_ms,
                            "truncated": run.truncated,
                        }
                        for run in runs
                    ],
                },
                occurred_at=completed_at,
            )
        )

        if overall is ValidationStatus.PASSED:
            execution = await self._transitions.apply(
                execution_id=execution_id,
                new_state=ExecutionState.PR_READY,
                actor_type=ActorType.SERVICE,
                actor_id=actor_id,
                reason="all mandatory deterministic validation suites passed",
                correlation_id=correlation,
                policy_decision_reference=str(patch.id),
            )
        else:
            execution = await self._transitions.apply(
                execution_id=execution_id,
                new_state=ExecutionState.NEEDS_HUMAN_REVIEW,
                actor_type=ActorType.SYSTEM,
                actor_id=actor_id,
                reason=f"deterministic validation {overall.value}; no pull request may be created",
                correlation_id=correlation,
                policy_decision_reference=str(patch.id),
            )

        logger.info(
            "validation_completed",
            execution_id=str(execution_id),
            patch_id=str(patch.id),
            attempt=attempt,
            status=overall.value,
            suites=len(runs),
        )
        return ValidationOutcome(execution=execution, patch=updated_patch, report=report)

    async def list_runs(
        self,
        execution_id: UUID,
        patch_id: UUID,
    ) -> list[ValidationRunRecord]:
        return await self._runs.list_for_patch(execution_id, patch_id)

    async def read_report(
        self,
        execution_id: UUID,
        *,
        patch_id: UUID | None = None,
    ) -> ValidationOutcome:
        """Return the persisted report without executing any suite again."""

        execution = await self._store.get_execution(execution_id)
        if execution is None:
            raise ExecutionNotFoundError
        patch = await self._select_patch(execution_id, patch_id)
        runs = await self._runs.list_for_patch(execution_id, patch.id)
        if not runs:
            raise ValidationStateError("no validation report exists for this patch")
        attempt = max(run.attempt for run in runs)
        current = tuple(run for run in runs if run.attempt == attempt)
        mandatory = [run.status for run in current if run.mandatory]
        return ValidationOutcome(
            execution=execution,
            patch=patch,
            report=ValidationReport(
                execution_id=execution_id,
                patch_id=patch.id,
                attempt=attempt,
                status=(
                    overall_validation_status(mandatory) if mandatory else patch.validation_status
                ),
                runs=current,
                started_at=min(run.started_at for run in current),
                completed_at=max(
                    (run.completed_at for run in current if run.completed_at is not None),
                    default=self._clock(),
                ),
            ),
        )

    async def _replay_passed(
        self,
        execution: ExecutionRecord,
        patch: PatchRecord,
    ) -> ValidationOutcome:
        """Return the persisted passing report without running anything twice."""

        runs = await self._runs.list_for_patch(execution.id, patch.id)
        if patch.validation_status is not ValidationStatus.PASSED or not runs:
            raise ValidationStateError(
                "the execution is ready but has no passing validation report"
            )
        attempt = max(run.attempt for run in runs)
        current = tuple(run for run in runs if run.attempt == attempt)
        overall = overall_validation_status([run.status for run in current if run.mandatory])
        if overall is not ValidationStatus.PASSED:
            raise ValidationStateError(
                "the execution is ready but a mandatory validation result is not passing"
            )
        return ValidationOutcome(
            execution=execution,
            patch=patch,
            report=ValidationReport(
                execution_id=execution.id,
                patch_id=patch.id,
                attempt=attempt,
                status=overall,
                runs=current,
                started_at=min(run.started_at for run in current),
                completed_at=max(
                    (run.completed_at for run in current if run.completed_at is not None),
                    default=self._clock(),
                ),
            ),
        )

    async def _select_patch(self, execution_id: UUID, patch_id: UUID | None) -> PatchRecord:
        if patch_id is not None:
            patch = await self._patches.get(execution_id, patch_id)
            if patch is None:
                raise ValidationStateError("the requested patch does not exist")
            return patch
        patches = await self._patches.list_for_execution(execution_id)
        if not patches:
            raise ValidationStateError("the execution has no patch to validate")
        return patches[-1]

    async def _load_verified_diff(self, patch: PatchRecord) -> tuple[bytes, ParsedDiff]:
        diff = await self._artifact_store.get(patch.diff_storage_key)
        if diff is None:
            raise ValidationIntegrityError("the stored patch diff is missing")
        if sha256_hex(diff) != patch.diff_hash:
            raise ValidationIntegrityError("the stored patch diff does not match its recorded hash")
        try:
            parsed = parse_unified_diff(
                diff,
                limits=DiffLimits(
                    max_bytes=self._settings.max_patch_bytes,
                    max_files=self._settings.max_patch_files,
                    max_lines=self._settings.max_patch_lines,
                ),
            )
        except PatchValidationError as exc:
            raise ValidationIntegrityError("the stored patch diff is no longer valid") from exc
        if set(parsed.paths) != set(patch.changed_files):
            raise ValidationIntegrityError("the stored diff does not match the recorded change set")
        return diff, parsed

    async def _reverify_policy(
        self,
        execution: ExecutionRecord,
        patch: PatchRecord,
        parsed: ParsedDiff,
    ) -> None:
        policy = evaluate_patch_policy(
            parsed=parsed,
            proposal=PatchPlanProposal(
                files_allowed_to_change=patch.plan.files_allowed_to_change,
                intended_behavior=patch.plan.intended_behavior,
                evidence_ids=patch.plan.evidence_ids,
                required_tests=patch.plan.required_tests,
                prohibited_changes=patch.plan.prohibited_changes,
                declared_risk_level=patch.risk_level,
            ),
            base_commit_sha=patch.base_commit_sha,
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
        if policy.status is not PatchPolicyStatus.ALLOWED:
            recovery = f"policy is now '{policy.status.value}'"
            raise ValidationIntegrityError(
                f"the patch no longer passes deterministic policy ({recovery})"
            )
        if policy.risk_level is not patch.risk_level:
            raise ValidationIntegrityError("the recorded patch risk is inconsistent with policy")

    async def _execute_suite(
        self,
        *,
        execution: ExecutionRecord,
        patch: PatchRecord,
        handle: SandboxHandle,
        suite: ValidationSuite,
        attempt: int,
    ) -> ValidationRunRecord:
        try:
            async with span(
                "validation.suite",
                attributes={
                    "validation.suite": suite.name,
                    "validation.gate": suite.gate.value,
                    "validation.mandatory": suite.mandatory,
                    "validation.attempt": attempt,
                },
            ):
                outcome = await self._runner.run(
                    handle,
                    suite,
                    execution_id=execution.id,
                    patch_id=patch.id,
                    attempt=attempt,
                )
        except Exception as exc:  # a broken runner is an audited error, not a pass
            logger.exception(
                "validation_suite_runner_failed",
                execution_id=str(execution.id),
                patch_id=str(patch.id),
                suite=suite.name,
                error_type=type(exc).__name__,
            )
            now = self._clock()
            outcome = SuiteOutcome(
                suite_name=suite.name,
                gate=suite.gate,
                mandatory=suite.mandatory,
                status=ValidationStatus.ERROR,
                started_at=now,
                completed_at=now,
                exit_code=None,
                duration_ms=0,
                output_bytes=0,
                truncated=False,
                report_reference=None,
                runner_image_digest=None,
            )

        record = ValidationRunRecord(
            id=uuid4(),
            execution_id=execution.id,
            patch_id=patch.id,
            suite_name=outcome.suite_name,
            gate=outcome.gate,
            mandatory=outcome.mandatory,
            attempt=attempt,
            status=outcome.status,
            started_at=outcome.started_at,
            completed_at=outcome.completed_at,
            exit_code=outcome.exit_code,
            duration_ms=outcome.duration_ms,
            output_bytes=outcome.output_bytes,
            truncated=outcome.truncated,
            report_reference=outcome.report_reference,
            runner_image_digest=outcome.runner_image_digest,
        )
        await self._runs.add(record)
        get_metrics().record_validation(
            gate=record.gate.value,
            result=record.status.value,
            mandatory=record.mandatory,
            duration_seconds=max(record.duration_ms, 0) / 1000.0,
        )
        await self._store.append_audit(
            AuditEventDraft(
                execution_id=execution.id,
                actor_type=ActorType.SERVICE,
                actor_id="validation-runner",
                action=_ACTION_SUITE,
                decision=record.status.value,
                metadata={
                    "patch_id": str(patch.id),
                    "suite_name": record.suite_name,
                    "gate": record.gate.value,
                    "mandatory": record.mandatory,
                    "attempt": record.attempt,
                    "exit_code": record.exit_code,
                    "duration_ms": record.duration_ms,
                    "output_bytes": record.output_bytes,
                    "truncated": record.truncated,
                    "runner_image_digest": record.runner_image_digest,
                },
                occurred_at=self._clock(),
            )
        )
        return record

    async def _cleanup(
        self,
        execution: ExecutionRecord,
        patch: PatchRecord,
        handle: SandboxHandle,
        correlation_id: str,
    ) -> None:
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
                metadata={"patch_id": str(patch.id), "phase": "validation"},
                occurred_at=self._clock(),
            )
        )
        await self._mark_failed(
            execution.id,
            "validation sandbox cleanup could not be verified",
            correlation_id,
        )
        raise SandboxCleanupError("sandbox cleanup could not be verified")

    async def _record_hard_failure(
        self,
        *,
        execution_id: UUID,
        patch: PatchRecord,
        action: str,
        code: str,
        correlation_id: str,
    ) -> None:
        await self._store.append_audit(
            AuditEventDraft(
                execution_id=execution_id,
                actor_type=ActorType.SYSTEM,
                actor_id="validation-service",
                action=action,
                decision="failed",
                metadata={"patch_id": str(patch.id), "code": code},
                occurred_at=self._clock(),
            )
        )
        await self._mark_failed(
            execution_id,
            "validation could not run in an isolated sandbox",
            correlation_id,
        )

    async def _mark_failed(
        self,
        execution_id: UUID,
        reason: str,
        correlation_id: str,
    ) -> None:
        current = await self._store.get_execution(execution_id)
        if current is None or current.status is ExecutionState.FAILED:
            return
        if current.status is ExecutionState.NEEDS_HUMAN_REVIEW:
            return
        await self._transitions.apply(
            execution_id=execution_id,
            new_state=ExecutionState.FAILED,
            actor_type=ActorType.SYSTEM,
            actor_id="validation-service",
            reason=reason,
            correlation_id=correlation_id,
        )


def _error_code(exc: Exception) -> str:
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) else type(exc).__name__
