"""Unit tests for the durable execution worker."""

from __future__ import annotations

import asyncio
import json
from typing import Any, cast
from uuid import UUID, uuid4

from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import (
    ExecutionState,
    FailureCategory,
    JobStage,
    JobStatus,
)
from test_resolution.domain.errors import LlmUnavailableError, ToolTransientError
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.state_machine import Transition
from test_resolution.ports.queue import FailureOutcome, QueueJob
from test_resolution.ports.repository import ExecutionRecord
from test_resolution.workers.execution_worker import ExecutionWorker
from tests.support.evidence import build_evidence_service
from tests.support.fakes import (
    InMemoryJobQueue,
    InMemoryWorkflowStore,
    valid_event_payload,
)
from tests.support.llm import FakeLlmProvider
from tests.support.mcp import FakeMcpClient
from tests.support.pipeline import build_pipeline

WORKER_ID = "worker-test"


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": AppEnvironment.TEST,
        "ci_webhook_secret": "worker-secret",
        "git_allowed_repositories": "bank/example-checkout",
        "git_allowed_branches": "feature/*",
        "queue_batch_size": 10,
        "queue_lease_seconds": 30,
        "queue_retry_base_seconds": 0.1,
        "queue_max_attempts": 3,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def make_worker(
    store: InMemoryWorkflowStore,
    queue: InMemoryJobQueue,
    settings: Settings | None = None,
    *,
    provider: FakeLlmProvider | None = None,
) -> ExecutionWorker:
    resolved_settings = settings or make_settings()
    pipeline = build_pipeline(store, resolved_settings, provider=provider)
    return ExecutionWorker(
        store=store,
        queue=queue,
        settings=resolved_settings,
        worker_id=WORKER_ID,
        evidence_service=pipeline.evidence.service,
        classification_service=pipeline.classification,
        investigation_service=pipeline.investigation,
    )


async def prepare(
    store: InMemoryWorkflowStore,
    queue: InMemoryJobQueue,
    *,
    max_attempts: int = 3,
    stage: JobStage = JobStage.VALIDATE_EVENT,
    payload: dict[str, Any] | None = None,
) -> tuple[UUID, UUID]:
    event = FailureEvent.model_validate(payload or valid_event_payload())
    result = await store.create_execution(
        event=event,
        correlation_id="worker-correlation",
        actor_id="ci-webhook",
        job_stage=JobStage.VALIDATE_EVENT,
        max_attempts=max_attempts,
    )
    job_id = queue.enqueue(result.execution.id, stage, max_attempts=max_attempts)
    return result.execution.id, job_id


class TransitionFailingStore(InMemoryWorkflowStore):
    """Store that fails one specific transition to exercise retry paths."""

    def __init__(self, failing_state: ExecutionState) -> None:
        super().__init__()
        self._failing_state = failing_state

    async def apply_transition(self, record: Transition) -> ExecutionRecord:
        if record.new_state is self._failing_state:
            msg = "simulated persistence failure"
            raise RuntimeError(msg)
        return await super().apply_transition(record)


class UnavailableQueue(InMemoryJobQueue):
    """Queue whose writes fail, modelling a database outage mid-job."""

    async def complete(self, job: QueueJob) -> None:
        msg = "queue unavailable"
        raise RuntimeError(msg)

    async def fail(
        self,
        job: QueueJob,
        *,
        error: str,
        base_delay_seconds: float,
    ) -> FailureOutcome:
        msg = "queue unavailable"
        raise RuntimeError(msg)


async def test_worker_advances_event_to_queued() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    execution_id, job_id = await prepare(store, queue)

    processed = await make_worker(store, queue).run_once()

    assert processed == 1
    assert store.executions[execution_id].status is ExecutionState.QUEUED
    assert store.transitions(execution_id) == ["validating_event", "queued"]
    assert store.audit_actions(execution_id) == [
        "execution.received",
        "execution.state_changed",
        "execution.state_changed",
    ]
    assert queue.status_of(job_id) is JobStatus.COMPLETED


async def test_worker_replay_is_idempotent() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    execution_id, _ = await prepare(store, queue)
    worker = make_worker(store, queue)
    await worker.run_once()

    # Evidence is collected, then the classification job runs. With no stored
    # text evidence the safe outcome is a human-review escalation.
    await worker.run_once()
    assert store.executions[execution_id].status is ExecutionState.COLLECTING_EVIDENCE
    await worker.run_once()
    assert store.executions[execution_id].status is ExecutionState.NEEDS_HUMAN_REVIEW

    replay_job = queue.enqueue(execution_id)
    await worker.run_once()

    assert store.executions[execution_id].status is ExecutionState.NEEDS_HUMAN_REVIEW
    assert store.transitions(execution_id) == [
        "validating_event",
        "queued",
        "collecting_evidence",
        "classifying",
        "needs_human_review",
    ]
    assert queue.status_of(replay_job) is JobStatus.COMPLETED


async def test_worker_rejects_repository_removed_from_allowlist() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    execution_id, job_id = await prepare(store, queue)

    worker = make_worker(store, queue, make_settings(git_allowed_repositories="bank/other"))
    await worker.run_once()

    assert store.executions[execution_id].status is ExecutionState.REJECTED
    assert store.transitions(execution_id) == ["validating_event", "rejected"]
    assert queue.status_of(job_id) is JobStatus.COMPLETED


async def test_worker_rejects_branch_removed_from_allowlist() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    execution_id, _ = await prepare(store, queue)

    worker = make_worker(store, queue, make_settings(git_allowed_branches="main"))
    await worker.run_once()

    assert store.executions[execution_id].status is ExecutionState.REJECTED
    assert store.transitions(execution_id) == ["validating_event", "rejected"]


async def test_worker_fails_when_stored_event_is_missing() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    execution_id, job_id = await prepare(store, queue)
    store.failure_events.pop(execution_id)

    await make_worker(store, queue).run_once()

    assert store.executions[execution_id].status is ExecutionState.FAILED
    assert store.transitions(execution_id) == ["validating_event", "failed"]
    assert queue.status_of(job_id) is JobStatus.COMPLETED


async def test_unsupported_stage_is_dead_lettered_and_fails_execution() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    execution_id, job_id = await prepare(store, queue, max_attempts=1)
    queue.jobs[job_id].stage = cast("JobStage", "unsupported_stage")

    await make_worker(store, queue).run_once()

    assert queue.status_of(job_id) is JobStatus.DEAD_LETTER
    assert "queue.job_dead_lettered" in store.audit_actions(execution_id)
    assert store.executions[execution_id].status is ExecutionState.FAILED


async def test_transient_failure_retries_then_dead_letters() -> None:
    store = TransitionFailingStore(ExecutionState.VALIDATING_EVENT)
    queue = InMemoryJobQueue()
    execution_id, job_id = await prepare(store, queue, max_attempts=2)
    worker = make_worker(store, queue)

    await worker.run_once()
    assert queue.status_of(job_id) is JobStatus.PENDING
    assert store.executions[execution_id].status is ExecutionState.RECEIVED

    queue.make_available(job_id)
    await worker.run_once()

    assert queue.status_of(job_id) is JobStatus.DEAD_LETTER
    assert "queue.job_dead_lettered" in store.audit_actions(execution_id)
    assert store.executions[execution_id].status is ExecutionState.FAILED


async def test_immediate_dead_letter_on_single_attempt_budget() -> None:
    store = TransitionFailingStore(ExecutionState.VALIDATING_EVENT)
    queue = InMemoryJobQueue()
    execution_id, job_id = await prepare(store, queue, max_attempts=1)

    await make_worker(store, queue).run_once()

    assert queue.status_of(job_id) is JobStatus.DEAD_LETTER
    assert store.executions[execution_id].status is ExecutionState.FAILED


async def test_stale_worker_cannot_complete_or_fail_a_reclaimed_job() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    _, job_id = await prepare(store, queue)

    first = (await queue.claim(batch_size=1, lease_seconds=30))[0]
    queue.expire_lease(first.id)
    second = (await queue.claim(batch_size=1, lease_seconds=30))[0]
    assert second.attempts == first.attempts + 1

    await queue.complete(first)
    assert queue.status_of(job_id) is JobStatus.IN_PROGRESS

    outcome = await queue.fail(first, error="stale worker", base_delay_seconds=0.1)
    assert outcome.applied is False
    assert outcome.dead_lettered is False
    assert queue.status_of(job_id) is JobStatus.IN_PROGRESS

    await queue.complete(second)
    assert queue.status_of(job_id) is JobStatus.COMPLETED


async def test_worker_survives_queue_outage_and_relies_on_lease_recovery() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    execution_id, _ = await prepare(store, queue)

    broken = UnavailableQueue()
    broken.jobs = queue.jobs

    processed = await make_worker(store, broken).run_once()

    assert processed == 1
    # State advanced, but the job row is still leased; after expiry another
    # worker will replay the stage, which must be idempotent.
    assert store.executions[execution_id].status is ExecutionState.QUEUED


async def test_run_loop_exits_when_stop_event_is_set() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    worker = make_worker(store, queue, make_settings(queue_poll_interval_seconds=0.01))

    stop_event = asyncio.Event()
    stop_event.set()

    await asyncio.wait_for(worker.run(stop_event), timeout=2)


async def test_missing_execution_is_dead_lettered() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    job_id = queue.enqueue(uuid4(), max_attempts=1)

    await make_worker(store, queue).run_once()

    assert queue.status_of(job_id) is JobStatus.DEAD_LETTER


async def test_execution_in_unexpected_state_is_dead_lettered() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    execution_id, job_id = await prepare(
        store,
        queue,
        max_attempts=1,
        stage=JobStage.COLLECT_EVIDENCE,
    )

    await make_worker(store, queue).run_once()

    assert queue.status_of(job_id) is JobStatus.DEAD_LETTER
    assert store.executions[execution_id].status is ExecutionState.FAILED


async def test_invalid_evidence_fails_execution_and_is_audited() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    execution_id, _ = await prepare(store, queue)
    settings = make_settings()
    harness = build_evidence_service(store, settings)
    harness.artifact_source.add("artifact-7f3c-report", b"{not json}")
    worker = ExecutionWorker(
        store=store,
        queue=queue,
        settings=settings,
        worker_id=WORKER_ID,
        evidence_service=harness.service,
    )

    await worker.run_once()  # validate -> queued, schedules evidence
    await worker.run_once()  # collect -> invalid artifact

    assert store.executions[execution_id].status is ExecutionState.FAILED
    assert "evidence.rejected" in store.audit_actions(execution_id)


async def test_missing_event_during_evidence_collection_fails_execution() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    execution_id, _ = await prepare(store, queue)
    worker = make_worker(store, queue)

    await worker.run_once()  # validate -> queued
    store.failure_events.pop(execution_id)
    await worker.run_once()  # collect -> missing event

    assert store.executions[execution_id].status is ExecutionState.FAILED
    assert store.transitions(execution_id)[-1] == "failed"


async def test_evidence_collection_without_a_service_is_dead_lettered() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    execution_id, job_id = await prepare(store, queue, max_attempts=1)
    settings = make_settings(queue_max_attempts=1)
    validating = ExecutionWorker(
        store=store,
        queue=queue,
        settings=settings,
        worker_id=WORKER_ID,
        evidence_service=build_evidence_service(store, settings).service,
    )
    await validating.run_once()

    without_evidence = ExecutionWorker(
        store=store,
        queue=queue,
        settings=settings,
        worker_id=WORKER_ID,
    )
    await without_evidence.run_once()

    assert queue.status_of(job_id) is JobStatus.COMPLETED
    evidence_jobs = [job for job in queue.jobs.values() if job.stage is JobStage.COLLECT_EVIDENCE]
    assert len(evidence_jobs) == 1
    assert queue.status_of(evidence_jobs[0].id) is JobStatus.DEAD_LETTER
    assert store.executions[execution_id].status is ExecutionState.FAILED


async def test_fenced_failure_does_not_touch_a_reclaimed_execution() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    execution_id, job_id = await prepare(store, queue)

    stale = (await queue.claim(batch_size=1, lease_seconds=30))[0]
    queue.expire_lease(stale.id)
    await queue.claim(batch_size=1, lease_seconds=30)

    worker = make_worker(store, queue)
    await worker._handle_failure(stale, RuntimeError("simulated crash"))

    assert queue.status_of(job_id) is JobStatus.IN_PROGRESS
    assert "queue.job_dead_lettered" not in store.audit_actions(execution_id)
    assert store.executions[execution_id].status is ExecutionState.RECEIVED


def report_bytes() -> bytes:
    payload = {
        "suites": [
            {
                "title": "root",
                "file": "tests/checkout.spec.ts",
                "specs": [
                    {
                        "title": "checkout succeeds",
                        "file": "tests/checkout.spec.ts",
                        "tests": [
                            {
                                "projectName": "chromium",
                                "results": [
                                    {
                                        "status": "failed",
                                        "error": {
                                            "message": (
                                                "TimeoutError: the Pay button was not visible"
                                            )
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ]
    }
    return json.dumps(payload).encode()


def make_pipeline_worker(
    store: InMemoryWorkflowStore,
    queue: InMemoryJobQueue,
    settings: Settings,
    *,
    provider: FakeLlmProvider | None = None,
    tool_client: FakeMcpClient | None = None,
    include_classification: bool = True,
) -> ExecutionWorker:
    pipeline = build_pipeline(store, settings, provider=provider, tool_client=tool_client)
    pipeline.evidence.artifact_source.add("artifact-7f3c-report", report_bytes())
    return ExecutionWorker(
        store=store,
        queue=queue,
        settings=settings,
        worker_id=WORKER_ID,
        evidence_service=pipeline.evidence.service,
        classification_service=pipeline.classification if include_classification else None,
        investigation_service=pipeline.investigation if include_classification else None,
    )


async def test_classification_auto_investigates_evidence_grounded_failure() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    settings = make_settings(llm_max_attempts=1, llm_retry_base_seconds=0)
    worker = make_pipeline_worker(store, queue, settings)
    execution_id, _ = await prepare(store, queue)

    await worker.run_once()  # validate -> queued
    await worker.run_once()  # collect evidence -> schedule classification
    await worker.run_once()  # classify -> investigating

    execution = store.executions[execution_id]
    assert execution.status is ExecutionState.INVESTIGATING
    assert execution.failure_category is FailureCategory.APPLICATION_BUG
    assert execution.confidence == 0.9
    assert "classification.completed" in store.audit_actions(execution_id)


async def test_model_outage_escalates_without_failing_the_execution() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    settings = make_settings(
        llm_max_attempts=1,
        llm_retry_base_seconds=0,
        queue_max_attempts=1,
    )
    provider = FakeLlmProvider(responses=[LlmUnavailableError("provider down")])
    worker = make_pipeline_worker(store, queue, settings, provider=provider)
    execution_id, _ = await prepare(store, queue)

    await worker.run_once()
    await worker.run_once()
    await worker.run_once()

    execution = store.executions[execution_id]
    assert execution.status is ExecutionState.NEEDS_HUMAN_REVIEW
    assert execution.failure_category is None
    assert "classification.inconclusive" in store.audit_actions(execution_id)
    classification_jobs = [
        job for job in queue.jobs.values() if job.stage is JobStage.CLASSIFY_FAILURE
    ]
    assert len(classification_jobs) == 1
    assert queue.status_of(classification_jobs[0].id) is JobStatus.COMPLETED


async def test_malformed_model_output_escalates_without_failing_the_execution() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    settings = make_settings(
        llm_max_attempts=1,
        llm_retry_base_seconds=0,
        queue_max_attempts=1,
    )
    provider = FakeLlmProvider(responses=["not-json"])
    worker = make_pipeline_worker(store, queue, settings, provider=provider)
    execution_id, _ = await prepare(store, queue)

    await worker.run_once()
    await worker.run_once()
    await worker.run_once()

    execution = store.executions[execution_id]
    assert execution.status is ExecutionState.NEEDS_HUMAN_REVIEW
    assert execution.failure_category is None
    assert "classification.inconclusive" in store.audit_actions(execution_id)


async def test_exhausted_llm_budget_escalates_without_failing_the_execution() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    settings = make_settings(
        llm_max_attempts=2,
        llm_max_calls_per_execution=1,
        llm_retry_base_seconds=0,
        queue_max_attempts=1,
    )
    provider = FakeLlmProvider(
        responses=["not-json", "still-not-json"],
    )
    worker = make_pipeline_worker(store, queue, settings, provider=provider)
    execution_id, _ = await prepare(store, queue)

    await worker.run_once()
    await worker.run_once()
    await worker.run_once()

    execution = store.executions[execution_id]
    assert execution.status is ExecutionState.NEEDS_HUMAN_REVIEW
    assert "classification.inconclusive" in store.audit_actions(execution_id)


async def test_classification_without_a_service_is_dead_lettered() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    settings = make_settings(queue_max_attempts=1, llm_max_attempts=1)
    worker = make_pipeline_worker(
        store,
        queue,
        settings,
        include_classification=False,
    )
    execution_id, _ = await prepare(store, queue)

    await worker.run_once()
    await worker.run_once()
    await worker.run_once()

    assert store.executions[execution_id].status is ExecutionState.FAILED
    classification_jobs = [
        job for job in queue.jobs.values() if job.stage is JobStage.CLASSIFY_FAILURE
    ]
    assert len(classification_jobs) == 1
    assert queue.status_of(classification_jobs[0].id) is JobStatus.DEAD_LETTER


def investigation_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "llm_max_attempts": 1,
        "llm_retry_base_seconds": 0,
        "queue_max_attempts": 1,
        "mcp_enabled": True,
        "mcp_allowed_servers": "local",
        "mcp_retry_attempts": 0,
        "mcp_retry_base_seconds": 0,
    }
    values.update(overrides)
    return make_settings(**values)


async def test_classification_schedules_bounded_investigation() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    settings = investigation_settings()
    worker = make_pipeline_worker(store, queue, settings)
    execution_id, _ = await prepare(store, queue)

    await worker.run_once()  # validate -> queued
    await worker.run_once()  # collect evidence -> schedule classification
    await worker.run_once()  # classify -> investigating, schedule investigation
    await worker.run_once()  # investigate -> two read-only tool calls

    execution = store.executions[execution_id]
    assert execution.status is ExecutionState.INVESTIGATING
    assert execution.mcp_call_count == 2
    assert "classification.completed" in store.audit_actions(execution_id)
    assert "investigation.completed" in store.audit_actions(execution_id)
    investigation_jobs = [job for job in queue.jobs.values() if job.stage is JobStage.INVESTIGATE]
    assert len(investigation_jobs) == 1
    assert queue.status_of(investigation_jobs[0].id) is JobStatus.COMPLETED
    assert len(store.tool_invocations) == 2


async def test_investigation_tool_failure_escalates_instead_of_failing() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    settings = investigation_settings()
    client = FakeMcpClient(responses=[ToolTransientError("tool down")])
    worker = make_pipeline_worker(store, queue, settings, tool_client=client)
    execution_id, _ = await prepare(store, queue)

    await worker.run_once()
    await worker.run_once()
    await worker.run_once()
    await worker.run_once()

    execution = store.executions[execution_id]
    assert execution.status is ExecutionState.NEEDS_HUMAN_REVIEW
    assert execution.mcp_call_count == 1
    assert "investigation.inconclusive" in store.audit_actions(execution_id)
    investigation_jobs = [job for job in queue.jobs.values() if job.stage is JobStage.INVESTIGATE]
    assert queue.status_of(investigation_jobs[0].id) is JobStatus.COMPLETED


async def test_investigation_requested_without_a_service_escalates() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    settings = investigation_settings()
    pipeline = build_pipeline(store, settings)
    pipeline.evidence.artifact_source.add("artifact-7f3c-report", report_bytes())
    worker = ExecutionWorker(
        store=store,
        queue=queue,
        settings=settings,
        worker_id=WORKER_ID,
        evidence_service=pipeline.evidence.service,
        classification_service=pipeline.classification,
    )
    execution_id, _ = await prepare(store, queue)

    await worker.run_once()
    await worker.run_once()
    await worker.run_once()

    assert store.executions[execution_id].status is ExecutionState.NEEDS_HUMAN_REVIEW
    assert store.transitions(execution_id)[-1] == "needs_human_review"
    assert not [job for job in queue.jobs.values() if job.stage is JobStage.INVESTIGATE]


async def test_investigation_job_claimed_too_early_is_dead_lettered() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    settings = investigation_settings()
    worker = make_pipeline_worker(store, queue, settings)
    _, job_id = await prepare(
        store,
        queue,
        max_attempts=1,
        stage=JobStage.INVESTIGATE,
    )

    await worker.run_once()

    assert queue.status_of(job_id) is JobStatus.DEAD_LETTER


async def test_shadow_mode_records_classification_without_investigating() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    settings = make_settings(
        llm_max_attempts=1,
        llm_retry_base_seconds=0,
        shadow_mode_enabled=True,
    )
    worker = make_pipeline_worker(store, queue, settings)
    execution_id, _ = await prepare(store, queue)

    await worker.run_once()  # validate -> queued
    await worker.run_once()  # collect evidence -> schedule classification
    await worker.run_once()  # classify -> shadow escalation

    execution = store.executions[execution_id]
    assert execution.status is ExecutionState.NEEDS_HUMAN_REVIEW
    assert execution.failure_category is FailureCategory.APPLICATION_BUG
    assert "shadow.classification_recorded" in store.audit_actions(execution_id)
    assert "classification.completed" in store.audit_actions(execution_id)
    assert not [job for job in queue.jobs.values() if job.stage is JobStage.INVESTIGATE]
