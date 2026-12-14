"""Idempotent pull-request creation from structured, deterministic evidence.

The agent only ever opens a pull request. It never merges, deploys, approves its
own change or changes branch protection. Creation is gated by configuration,
requires a passing deterministic validation report and is deduplicated by a
stable execution-specific head branch.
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
    PullRequestStatus,
    RiskLevel,
    ValidationStatus,
)
from test_resolution.domain.errors import (
    ExecutionNotFoundError,
    FailureEventMissingError,
    PullRequestDisabledError,
    PullRequestProviderError,
    PullRequestStateError,
    PullRequestValidationError,
)
from test_resolution.domain.pull_requests import (
    EvidenceSummary,
    PullRequestContext,
    PullRequestDraft,
    ValidationSummary,
    render_pull_request,
)
from test_resolution.observability import get_metrics, span
from test_resolution.ports.evidence import EvidenceStore
from test_resolution.ports.patches import PatchRecord, PatchStore
from test_resolution.ports.pull_requests import (
    PullRequestProvider,
    PullRequestRecord,
    PullRequestRef,
    PullRequestStore,
)
from test_resolution.ports.repository import ExecutionRecord, WorkflowStore
from test_resolution.ports.validation import ValidationRunRecord, ValidationRunStore

logger = structlog.get_logger(__name__)

_ACTION_CREATED = "pull_request.created"
_ACTION_REUSED = "pull_request.reused"


@dataclass(frozen=True, slots=True)
class PullRequestOutcome:
    """Result of one idempotent pull-request attempt."""

    execution: ExecutionRecord
    patch: PatchRecord
    pull_request: PullRequestRecord
    draft: PullRequestDraft
    created: bool


class PullRequestService:
    """Create an auditable, duplicate-safe pull request for a validated patch."""

    def __init__(
        self,
        *,
        store: WorkflowStore,
        patches: PatchStore,
        validation_runs: ValidationRunStore,
        evidence_store: EvidenceStore,
        pull_requests: PullRequestStore,
        provider: PullRequestProvider,
        settings: Settings,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._patches = patches
        self._runs = validation_runs
        self._evidence = evidence_store
        self._pull_requests = pull_requests
        self._provider = provider
        self._settings = settings
        self._clock = clock or (lambda: datetime.now(UTC))
        self._transitions = TransitionService(store=store)

    async def create(
        self,
        execution_id: UUID,
        *,
        patch_id: UUID | None = None,
        actor_id: str = "pull-request-service",
        correlation_id: str | None = None,
    ) -> PullRequestOutcome:
        if not self._settings.pr_creation_enabled:
            raise PullRequestDisabledError("pull request creation is disabled by configuration")

        execution = await self._store.get_execution(execution_id)
        if execution is None:
            raise ExecutionNotFoundError
        correlation = correlation_id or execution.correlation_id
        patch = await self._select_patch(execution_id, patch_id)

        if execution.status not in {
            ExecutionState.PR_READY,
            ExecutionState.PR_CREATED,
            ExecutionState.HUMAN_REVIEW,
        }:
            raise PullRequestStateError(
                f"execution is in '{execution.status.value}', not 'pr_ready'"
            )

        head_branch = self._head_branch(execution.id)
        existing = await self._pull_requests.find_by_head(
            provider=self._provider.name,
            repository=execution.repository_id,
            head_branch=head_branch,
        )
        if existing is not None:
            return await self._finish(
                execution,
                patch,
                existing,
                created=False,
                correlation_id=correlation,
            )

        if execution.status is ExecutionState.HUMAN_REVIEW:
            raise PullRequestStateError("the execution is already awaiting human review")

        draft = await self._render(execution, patch)

        try:
            async with span(
                "pull_request.publish",
                attributes={
                    "pull_request.provider": self._provider.name,
                    "pull_request.base_branch": self._settings.pr_base_branch,
                },
            ):
                open_ref = await self._provider.find_open(
                    repository=execution.repository_id,
                    head_branch=head_branch,
                )
                if open_ref is None:
                    open_ref = await self._provider.create(
                        repository=execution.repository_id,
                        base_branch=self._settings.pr_base_branch,
                        head_branch=head_branch,
                        title=draft.title,
                        body=draft.body,
                    )
                    created = True
                else:
                    created = False
        except Exception as exc:
            raise PullRequestProviderError("the source-control provider failed") from exc

        record = self._record(
            execution=execution,
            patch=patch,
            reference=open_ref,
            head_branch=head_branch,
            draft=draft,
        )
        await self._pull_requests.add(record)
        return await self._finish(
            execution,
            patch,
            record,
            created=created,
            correlation_id=correlation,
        )

    async def list_for_execution(self, execution_id: UUID) -> list[PullRequestRecord]:
        return await self._pull_requests.list_for_execution(execution_id)

    async def _select_patch(self, execution_id: UUID, patch_id: UUID | None) -> PatchRecord:
        if patch_id is not None:
            patch = await self._patches.get(execution_id, patch_id)
            if patch is None:
                raise PullRequestStateError("the requested patch does not exist")
            return patch
        patches = await self._patches.list_for_execution(execution_id)
        if not patches:
            raise PullRequestValidationError("the execution has no validated patch")
        return patches[-1]

    def _head_branch(self, execution_id: UUID) -> str:
        branch = f"{self._settings.pr_head_branch_prefix}/{execution_id}"
        if len(branch) > 255:
            msg = "configured PR head branch prefix produces an invalid branch name"
            raise PullRequestStateError(msg)
        return branch

    async def _render(
        self,
        execution: ExecutionRecord,
        patch: PatchRecord,
    ) -> PullRequestDraft:
        if patch.policy_status is not PatchPolicyStatus.ALLOWED:
            raise PullRequestValidationError("the patch did not pass deterministic policy")
        if patch.validation_status is not ValidationStatus.PASSED:
            raise PullRequestValidationError(
                "deterministic validation has not passed; no pull request may be created"
            )

        event = await self._store.get_failure_event(execution.id)
        if event is None:
            raise FailureEventMissingError

        runs = await self._runs.list_for_patch(execution.id, patch.id)
        if not runs:
            raise PullRequestValidationError("no validation report exists for this patch")
        attempt = max(run.attempt for run in runs)
        latest = tuple(run for run in runs if run.attempt == attempt)
        if any(run.mandatory and run.status is not ValidationStatus.PASSED for run in latest):
            raise PullRequestValidationError(
                "a mandatory validation suite did not pass; no pull request may be created"
            )

        evidence = await self._evidence.list_for_execution(execution.id)
        suite_commands = {
            suite.name: suite.display_command
            for suite in (
                self._settings.validation_suite_set.suites
                if self._settings.validation_suite_set
                else ()
            )
        }

        context = PullRequestContext(
            execution_id=str(execution.id),
            correlation_id=execution.correlation_id,
            event_id=str(execution.event_id),
            repository=execution.repository_id,
            base_commit_sha=patch.base_commit_sha,
            source_branch=execution.branch,
            ci_run_id=execution.ci_run_id,
            failed_tests=tuple(test.test_id for test in event.failed_tests),
            failure_category=(
                execution.failure_category.value if execution.failure_category else "unknown"
            ),
            confidence=execution.confidence,
            intended_behavior=patch.plan.intended_behavior,
            evidence=tuple(
                EvidenceSummary(
                    evidence_id=str(item.id),
                    kind=item.kind.value,
                    content_hash=item.content_hash,
                )
                for item in evidence
            ),
            changed_files=patch.changed_files,
            lines_added=patch.lines_added,
            lines_removed=patch.lines_removed,
            risk_level=patch.risk_level.value,
            policy_status=patch.policy_status.value,
            protected_categories=patch.protected_categories,
            validation=tuple(self._validation_summary(run, suite_commands) for run in latest),
            validation_status=patch.validation_status.value,
            runner_identity=_runner_identity(latest),
            remaining_uncertainty=_remaining_uncertainty(patch),
            audit_reference=f"execution/{execution.id}/audit-chain",
        )
        return render_pull_request(context)

    @staticmethod
    def _validation_summary(
        run: ValidationRunRecord,
        suite_commands: dict[str, str],
    ) -> ValidationSummary:
        return ValidationSummary(
            suite_name=run.suite_name,
            gate=run.gate.value,
            mandatory=run.mandatory,
            status=run.status.value,
            command=suite_commands.get(run.suite_name, run.suite_name),
            duration_ms=run.duration_ms,
        )

    def _record(
        self,
        *,
        execution: ExecutionRecord,
        patch: PatchRecord,
        reference: PullRequestRef,
        head_branch: str,
        draft: PullRequestDraft,
    ) -> PullRequestRecord:
        now = self._clock()
        return PullRequestRecord(
            id=uuid4(),
            execution_id=execution.id,
            patch_id=patch.id,
            provider=self._provider.name,
            repository=execution.repository_id,
            base_branch=self._settings.pr_base_branch,
            head_branch=head_branch,
            external_id=reference.external_id,
            number=reference.number,
            url=reference.url,
            title=draft.title,
            body=draft.body,
            body_hash=draft.body_hash,
            status=PullRequestStatus.OPEN,
            created_at=now,
            updated_at=now,
        )

    async def _finish(
        self,
        execution: ExecutionRecord,
        patch: PatchRecord,
        record: PullRequestRecord,
        *,
        created: bool,
        correlation_id: str,
    ) -> PullRequestOutcome:
        if execution.status is ExecutionState.PR_READY:
            execution = await self._transitions.apply(
                execution_id=execution.id,
                new_state=ExecutionState.PR_CREATED,
                actor_type=ActorType.SERVICE,
                actor_id="pull-request-service",
                reason="validated patch published as an open pull request",
                correlation_id=correlation_id,
                policy_decision_reference=str(patch.id),
            )
        if execution.status is ExecutionState.PR_CREATED:
            execution = await self._transitions.apply(
                execution_id=execution.id,
                new_state=ExecutionState.HUMAN_REVIEW,
                actor_type=ActorType.SYSTEM,
                actor_id="pull-request-service",
                reason="pull request requires a human reviewer before any merge",
                correlation_id=correlation_id,
                policy_decision_reference=str(patch.id),
            )

        updated = await self._store.set_pr_reference(execution.id, pr_reference=record.url)
        if updated is not None:
            execution = updated
        await self._store.append_audit(
            AuditEventDraft(
                execution_id=execution.id,
                actor_type=ActorType.SERVICE,
                actor_id="pull-request-service",
                action=_ACTION_CREATED if created else _ACTION_REUSED,
                decision="created" if created else "reused",
                metadata={
                    "patch_id": str(patch.id),
                    "pull_request_id": str(record.id),
                    "provider": record.provider,
                    "number": record.number,
                    "head_branch": record.head_branch,
                    "body_hash": record.body_hash,
                    "validation_status": patch.validation_status.value,
                    "risk_level": patch.risk_level.value,
                },
                occurred_at=self._clock(),
            )
        )
        get_metrics().record_pull_request(created=created)
        logger.info(
            "pull_request_ready",
            execution_id=str(execution.id),
            pull_request_id=str(record.id),
            created=created,
            number=record.number,
        )
        draft = PullRequestDraft(title=record.title, body=record.body, body_hash=record.body_hash)
        return PullRequestOutcome(
            execution=execution,
            patch=patch,
            pull_request=record,
            draft=draft,
            created=created,
        )


def _runner_identity(runs: tuple[ValidationRunRecord, ...]) -> str | None:
    for run in runs:
        if run.runner_image_digest:
            return run.runner_image_digest
    return None


def _remaining_uncertainty(patch: PatchRecord) -> tuple[str, ...]:
    items: list[str] = []
    if patch.protected_categories:
        items.append(
            "Protected categories require specialist security review: "
            + ", ".join(patch.protected_categories)
        )
    if patch.risk_level in {RiskLevel.HIGH, RiskLevel.CRITICAL}:
        items.append("The effective risk is high or critical, so a senior reviewer must approve.")
    items.append("The agent never merges or deploys; a human owns the final merge decision.")
    return tuple(items)
