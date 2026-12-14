"""Execution worker: consumes durable jobs and advances persisted state.

The worker is deliberately idempotent. A job may be reclaimed after a crash, so
every step checks current persisted state and treats re-application as success.
Failed jobs are retried with exponential backoff and eventually dead-lettered
with an audit record.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
from typing import Any
from uuid import UUID

import structlog

from test_resolution.application.classification import ClassificationService
from test_resolution.application.evidence import EvidenceService
from test_resolution.application.investigation import InvestigationService
from test_resolution.application.workflow import TransitionService
from test_resolution.config.logging import configure_logging
from test_resolution.config.settings import Settings, get_settings
from test_resolution.domain.audit import AuditEventDraft
from test_resolution.domain.enums import ActorType, ExecutionState, JobStage
from test_resolution.domain.errors import (
    ClassificationValidationError,
    EvidenceValidationError,
    ExecutionNotFoundError,
    FailureEventMissingError,
    LlmError,
    QueueJobError,
    ToolError,
)
from test_resolution.domain.policies import (
    BranchNotAllowedError,
    RepositoryNotAllowedError,
    ensure_branch_allowed,
    ensure_repository_allowed,
)
from test_resolution.domain.state_machine import TERMINAL_STATES
from test_resolution.observability import (
    current_trace_context,
    ensure_observability,
    extract_trace_context,
    get_metrics,
    span,
)
from test_resolution.ports.queue import JobQueue, QueueJob
from test_resolution.ports.repository import ExecutionRecord, WorkflowStore

logger = structlog.get_logger(__name__)


def default_worker_id() -> str:
    """Return a stable-enough identity for audit records on this process."""

    hostname = socket.gethostname()[:80]
    return f"worker-{hostname}-{os.getpid()}"[:255]


class ExecutionWorker:
    """Claim and process durable queue jobs."""

    def __init__(
        self,
        *,
        store: WorkflowStore,
        queue: JobQueue,
        settings: Settings,
        worker_id: str | None = None,
        evidence_service: EvidenceService | None = None,
        classification_service: ClassificationService | None = None,
        investigation_service: InvestigationService | None = None,
    ) -> None:
        self._store = store
        self._queue = queue
        self._settings = settings
        self._worker_id = worker_id or default_worker_id()
        self._transitions = TransitionService(store=store)
        self._evidence_service = evidence_service
        self._classification_service = classification_service
        self._investigation_service = investigation_service

    @property
    def worker_id(self) -> str:
        return self._worker_id

    async def run_once(self) -> int:
        """Process at most one batch and return how many jobs were handled."""

        jobs = await self._queue.claim(
            batch_size=self._settings.queue_batch_size,
            lease_seconds=self._settings.queue_lease_seconds,
        )
        await self._refresh_queue_depth()
        for job in jobs:
            stage = getattr(job.stage, "value", job.stage)
            parent = extract_trace_context(job.payload)
            try:
                async with span(
                    f"worker.job.{stage}",
                    attributes={
                        "messaging.system": "postgres",
                        "messaging.operation": "process",
                        "app.job.stage": stage,
                        "app.job.attempt": job.attempts,
                        "app.job.max_attempts": job.max_attempts,
                        "execution.id": str(job.execution_id),
                    },
                    context=parent,
                ):
                    await self._handle(job)
                await self._queue.complete(job)
            except Exception as exc:  # job boundary: never let one job kill the loop
                get_metrics().record_worker_failure(
                    stage=str(stage),
                    error_type=type(exc).__name__,
                )
                logger.exception(
                    "queue_job_failed",
                    job_id=str(job.id),
                    execution_id=str(job.execution_id),
                    stage=stage,
                    attempts=job.attempts,
                    error_type=type(exc).__name__,
                )
                try:
                    await self._handle_failure(job, exc)
                except Exception as nested:  # database outage: fall back to lease expiry
                    logger.exception(
                        "queue_job_failure_handling_failed",
                        job_id=str(job.id),
                        error_type=type(nested).__name__,
                    )
        if jobs:
            await self._refresh_queue_depth()
        return len(jobs)

    async def _refresh_queue_depth(self) -> None:
        try:
            depth = await self._queue.depth()
        except Exception as exc:  # metrics must never break job processing
            logger.warning("queue_depth_unavailable", error_type=type(exc).__name__)
            return
        get_metrics().record_queue_depth(depth)

    async def run(self, stop_event: asyncio.Event) -> None:
        """Poll until ``stop_event`` is set, sleeping when the queue is empty."""

        logger.info("worker_started", worker_id=self._worker_id)
        while not stop_event.is_set():
            processed = await self.run_once()
            if processed:
                continue
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=self._settings.queue_poll_interval_seconds,
                )
            except TimeoutError:
                continue
        logger.info("worker_stopped", worker_id=self._worker_id)

    async def _handle(self, job: QueueJob) -> None:
        stage: Any = job.stage
        if stage is JobStage.VALIDATE_EVENT:
            await self._handle_validate_event(job)
            return
        if stage is JobStage.COLLECT_EVIDENCE:
            await self._handle_collect_evidence(job)
            return
        if stage is JobStage.CLASSIFY_FAILURE:
            await self._handle_classify_failure(job)
            return
        if stage is JobStage.INVESTIGATE:
            await self._handle_investigate(job)
            return
        msg = f"unsupported job stage: {stage}"
        raise QueueJobError(msg)

    async def _handle_validate_event(self, job: QueueJob) -> None:
        execution = await self._store.get_execution(job.execution_id)
        if execution is None:
            raise ExecutionNotFoundError

        if execution.status in TERMINAL_STATES:
            return

        if execution.status in {ExecutionState.QUEUED, ExecutionState.COLLECTING_EVIDENCE}:
            # Replay after a crash between the state change and job publication.
            await self._schedule_evidence_collection(job.execution_id)
            return

        if execution.status not in {
            ExecutionState.RECEIVED,
            ExecutionState.VALIDATING_EVENT,
        }:
            return

        if execution.status is ExecutionState.RECEIVED:
            execution = await self._transitions.apply(
                execution_id=job.execution_id,
                new_state=ExecutionState.VALIDATING_EVENT,
                actor_type=ActorType.SERVICE,
                actor_id=self._worker_id,
                reason="worker claimed durable ingestion job",
                correlation_id=execution.correlation_id,
            )

        event = await self._store.get_failure_event(job.execution_id)
        if event is None:
            await self._fail_execution(
                execution,
                reason="stored failure event payload is missing",
            )
            return

        try:
            ensure_repository_allowed(
                event.repository,
                self._settings.git_allowed_repositories_list,
            )
            ensure_branch_allowed(
                event.branch,
                self._settings.git_allowed_branches_list,
            )
        except (RepositoryNotAllowedError, BranchNotAllowedError):
            await self._transitions.apply(
                execution_id=job.execution_id,
                new_state=ExecutionState.REJECTED,
                actor_type=ActorType.SERVICE,
                actor_id=self._worker_id,
                reason="repository or branch is no longer on the ingestion allowlist",
                correlation_id=execution.correlation_id,
            )
            return

        await self._transitions.apply(
            execution_id=job.execution_id,
            new_state=ExecutionState.QUEUED,
            actor_type=ActorType.SERVICE,
            actor_id=self._worker_id,
            reason="event validated and queued for evidence collection",
            correlation_id=execution.correlation_id,
        )
        await self._schedule_evidence_collection(job.execution_id)

    async def _schedule_evidence_collection(self, execution_id: UUID) -> None:
        stage = JobStage.COLLECT_EVIDENCE
        await self._queue.schedule(
            execution_id=execution_id,
            stage=stage,
            idempotency_key=f"{execution_id}:{stage.value}",
            payload=current_trace_context(),
            max_attempts=self._settings.queue_max_attempts,
        )

    async def _schedule_classification(self, execution_id: UUID) -> None:
        stage = JobStage.CLASSIFY_FAILURE
        await self._queue.schedule(
            execution_id=execution_id,
            stage=stage,
            idempotency_key=f"{execution_id}:{stage.value}",
            payload=current_trace_context(),
            max_attempts=self._settings.queue_max_attempts,
        )

    async def _schedule_investigation(self, execution_id: UUID) -> None:
        stage = JobStage.INVESTIGATE
        await self._queue.schedule(
            execution_id=execution_id,
            stage=stage,
            idempotency_key=f"{execution_id}:{stage.value}",
            payload=current_trace_context(),
            max_attempts=self._settings.queue_max_attempts,
        )

    async def _handle_collect_evidence(self, job: QueueJob) -> None:
        execution = await self._store.get_execution(job.execution_id)
        if execution is None:
            raise ExecutionNotFoundError
        if execution.status in TERMINAL_STATES:
            return

        if execution.status is ExecutionState.QUEUED:
            execution = await self._transitions.apply(
                execution_id=job.execution_id,
                new_state=ExecutionState.COLLECTING_EVIDENCE,
                actor_type=ActorType.SERVICE,
                actor_id=self._worker_id,
                reason="worker claimed durable evidence-collection job",
                correlation_id=execution.correlation_id,
            )

        if execution.status is not ExecutionState.COLLECTING_EVIDENCE:
            if execution.status in {
                ExecutionState.RECEIVED,
                ExecutionState.VALIDATING_EVENT,
            }:
                msg = "evidence job was claimed before event validation completed"
                raise QueueJobError(msg)
            return

        if self._evidence_service is None:
            msg = "evidence collection is not configured"
            raise QueueJobError(msg)

        try:
            await self._evidence_service.collect(job.execution_id)
        except EvidenceValidationError as exc:
            await self._store.append_audit(
                AuditEventDraft(
                    execution_id=job.execution_id,
                    actor_type=ActorType.SYSTEM,
                    actor_id=self._worker_id,
                    action="evidence.rejected",
                    decision="failed",
                    metadata={"code": exc.code},
                )
            )
            await self._fail_execution(
                execution,
                reason=f"evidence validation failed: {exc.code}",
            )
        except FailureEventMissingError:
            await self._fail_execution(
                execution,
                reason="stored failure event payload is missing",
            )
        else:
            await self._schedule_classification(job.execution_id)

    async def _handle_classify_failure(self, job: QueueJob) -> None:
        execution = await self._store.get_execution(job.execution_id)
        if execution is None:
            raise ExecutionNotFoundError
        if execution.status in TERMINAL_STATES:
            return

        if execution.status is ExecutionState.COLLECTING_EVIDENCE:
            execution = await self._transitions.apply(
                execution_id=job.execution_id,
                new_state=ExecutionState.CLASSIFYING,
                actor_type=ActorType.SERVICE,
                actor_id=self._worker_id,
                reason="worker claimed durable classification job",
                correlation_id=execution.correlation_id,
            )

        if execution.status is not ExecutionState.CLASSIFYING:
            if execution.status in {
                ExecutionState.RECEIVED,
                ExecutionState.VALIDATING_EVENT,
                ExecutionState.QUEUED,
                ExecutionState.COLLECTING_EVIDENCE,
            }:
                msg = "classification job was claimed before evidence collection completed"
                raise QueueJobError(msg)
            return

        if self._classification_service is None:
            msg = "classification is not configured"
            raise QueueJobError(msg)

        try:
            result = await self._classification_service.classify(job.execution_id)
        except (LlmError, ClassificationValidationError) as exc:
            # The model is a bounded component: an outage or invalid output is
            # an inconclusive result, not a workflow failure.
            code = getattr(exc, "code", "invalid_classification")
            await self._transitions.apply(
                execution_id=job.execution_id,
                new_state=ExecutionState.NEEDS_HUMAN_REVIEW,
                actor_type=ActorType.SYSTEM,
                actor_id=self._worker_id,
                reason=f"classification inconclusive: {code}",
                correlation_id=execution.correlation_id,
            )
            return

        if self._settings.shadow_mode_enabled:
            # Stage 1 shadow mode: record the real classification for review and
            # metrics, then escalate. Never investigate autonomously, never patch
            # and never open a pull request.
            await self._store.append_audit(
                AuditEventDraft(
                    execution_id=job.execution_id,
                    actor_type=ActorType.SYSTEM,
                    actor_id=self._worker_id,
                    action="shadow.classification_recorded",
                    decision=(
                        "auto_investigate" if result.decision.auto_investigate else "human_review"
                    ),
                    metadata={
                        "category": result.assessment.category.value,
                        "confidence": result.assessment.confidence,
                        "evidence_count": result.evidence_count,
                        "policy_reason": result.decision.reason,
                    },
                    occurred_at=execution.updated_at,
                )
            )
            await self._transitions.apply(
                execution_id=job.execution_id,
                new_state=ExecutionState.NEEDS_HUMAN_REVIEW,
                actor_type=ActorType.SYSTEM,
                actor_id=self._worker_id,
                reason="shadow mode: classification recorded without autonomous action",
                correlation_id=execution.correlation_id,
            )
            return

        if result.decision.auto_investigate:
            if self._investigation_service is None:
                await self._transitions.apply(
                    execution_id=job.execution_id,
                    new_state=ExecutionState.NEEDS_HUMAN_REVIEW,
                    actor_type=ActorType.SYSTEM,
                    actor_id=self._worker_id,
                    reason="investigation was requested but is not configured",
                    correlation_id=execution.correlation_id,
                )
                return
            await self._transitions.apply(
                execution_id=job.execution_id,
                new_state=ExecutionState.INVESTIGATING,
                actor_type=ActorType.SERVICE,
                actor_id=self._worker_id,
                reason=result.decision.reason,
                correlation_id=execution.correlation_id,
            )
            await self._schedule_investigation(job.execution_id)
        else:
            await self._transitions.apply(
                execution_id=job.execution_id,
                new_state=ExecutionState.NEEDS_HUMAN_REVIEW,
                actor_type=ActorType.SYSTEM,
                actor_id=self._worker_id,
                reason=result.decision.reason,
                correlation_id=execution.correlation_id,
            )

    async def _handle_investigate(self, job: QueueJob) -> None:
        execution = await self._store.get_execution(job.execution_id)
        if execution is None:
            raise ExecutionNotFoundError
        if execution.status in TERMINAL_STATES:
            return

        if execution.status is ExecutionState.CLASSIFYING:
            execution = await self._transitions.apply(
                execution_id=job.execution_id,
                new_state=ExecutionState.INVESTIGATING,
                actor_type=ActorType.SERVICE,
                actor_id=self._worker_id,
                reason="worker claimed durable investigation job",
                correlation_id=execution.correlation_id,
            )

        if execution.status is not ExecutionState.INVESTIGATING:
            if execution.status in {
                ExecutionState.RECEIVED,
                ExecutionState.VALIDATING_EVENT,
                ExecutionState.QUEUED,
                ExecutionState.COLLECTING_EVIDENCE,
                ExecutionState.CLASSIFYING,
            }:
                msg = "investigation job was claimed before classification completed"
                raise QueueJobError(msg)
            return

        if self._investigation_service is None:
            msg = "investigation is not configured"
            raise QueueJobError(msg)

        try:
            await self._investigation_service.investigate(job.execution_id)
        except ToolError as exc:
            # A disabled, unavailable, misconfigured or over-budget tool is an
            # inconclusive investigation, never an autonomous failure.
            await self._store.append_audit(
                AuditEventDraft(
                    execution_id=job.execution_id,
                    actor_type=ActorType.SYSTEM,
                    actor_id=self._worker_id,
                    action="investigation.inconclusive",
                    decision="escalated",
                    metadata={"code": exc.code, "error_type": type(exc).__name__},
                )
            )
            await self._transitions.apply(
                execution_id=job.execution_id,
                new_state=ExecutionState.NEEDS_HUMAN_REVIEW,
                actor_type=ActorType.SYSTEM,
                actor_id=self._worker_id,
                reason=f"investigation inconclusive: {exc.code}",
                correlation_id=execution.correlation_id,
            )

    async def _handle_failure(self, job: QueueJob, exc: Exception) -> None:
        outcome = await self._queue.fail(
            job,
            error=f"{type(exc).__name__}: {exc}"[:1024],
            base_delay_seconds=self._settings.queue_retry_base_seconds,
        )
        if not outcome.applied:
            logger.warning(
                "queue_job_failure_fenced",
                job_id=str(job.id),
                attempts=job.attempts,
            )
            return
        if not outcome.dead_lettered:
            return

        await self._store.append_audit(
            AuditEventDraft(
                execution_id=job.execution_id,
                actor_type=ActorType.SYSTEM,
                actor_id=self._worker_id,
                action="queue.job_dead_lettered",
                decision="dead_letter",
                metadata={
                    "stage": getattr(job.stage, "value", job.stage),
                    "attempts": job.attempts,
                    "max_attempts": job.max_attempts,
                    "error_type": type(exc).__name__,
                },
            )
        )
        execution = await self._store.get_execution(job.execution_id)
        if execution is not None:
            await self._fail_execution(
                execution,
                reason="durable job exhausted its retry budget",
            )

    async def _fail_execution(self, execution: ExecutionRecord, *, reason: str) -> None:
        if execution.status in TERMINAL_STATES:
            return
        try:
            await self._transitions.apply(
                execution_id=execution.id,
                new_state=ExecutionState.FAILED,
                actor_type=ActorType.SYSTEM,
                actor_id=self._worker_id,
                reason=reason,
                correlation_id=execution.correlation_id,
            )
        except Exception as exc:  # last resort: never crash the worker loop
            logger.exception(
                "execution_failure_transition_failed",
                execution_id=str(execution.id),
                error_type=type(exc).__name__,
            )


def _install_signal_handlers(stop_event: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError, ValueError):
            # Windows event loops and some embedded runtimes do not support this.
            continue


async def main() -> None:
    """Worker process entry point."""

    settings = get_settings()
    configure_logging(
        log_level=settings.log_level.value,
        json_logs=settings.json_logs,
    )
    observability = ensure_observability(settings)

    if settings.worker_metrics_enabled:
        # Lazy import keeps the scrape server out of the unit-test import graph.
        from prometheus_client import start_http_server

        start_http_server(
            settings.worker_metrics_port,
            addr=settings.worker_metrics_host,
            registry=observability.registry,
        )
        logger.info(
            "worker_metrics_listening",
            host=settings.worker_metrics_host,
            port=settings.worker_metrics_port,
        )

    # Imported lazily so the module can be unit-tested without building a pool.
    from test_resolution.composition import build_container

    container = build_container(settings)
    worker = ExecutionWorker(
        store=container.workflow_store,
        queue=container.job_queue,
        settings=settings,
        evidence_service=container.evidence_service,
        classification_service=container.classification_service,
        investigation_service=container.investigation_service,
    )
    stop_event = asyncio.Event()
    _install_signal_handlers(stop_event)
    try:
        await worker.run(stop_event)
    finally:
        await container.aclose()
        observability.tracer_provider.shutdown()


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
