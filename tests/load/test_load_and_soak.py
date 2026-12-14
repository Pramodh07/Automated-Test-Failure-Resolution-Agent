"""Sustained load and soak tests for the durable worker.

These tests are opt-in because they are slower than the default suite and are
not meaningful on every edit:

    uv run pytest tests/load -m load
    $env:RUN_LOAD_TESTS=1; uv run pytest tests/load -m load

They run the real in-memory port implementations with the real worker, evidence,
classification and investigation services. No network, database, model or
sandbox is touched.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any
from uuid import UUID

import pytest
from pydantic import SecretStr

from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import ExecutionState, JobStage, JobStatus
from test_resolution.domain.events import FailureEvent
from test_resolution.workers.execution_worker import ExecutionWorker
from tests.support.fakes import (
    InMemoryJobQueue,
    InMemoryWorkflowStore,
    valid_event_payload,
)
from tests.support.pipeline import build_pipeline

pytestmark = [
    pytest.mark.load,
    pytest.mark.skipif(
        os.environ.get("RUN_LOAD_TESTS") != "1",
        reason="set RUN_LOAD_TESTS=1 to run load and soak tests",
    ),
]

_LOADS = 40
_SOAK_ROUNDS = 20
_CASES_PER_SOAK_ROUND = 2
_MAX_STAGE_JOBS = 4
_MAX_AUDITS_PER_EXECUTION = 16


def _settings(batch_size: int) -> Settings:
    return Settings(
        _env_file=None,
        app_env=AppEnvironment.TEST,
        ci_webhook_secret=SecretStr("load-test-secret"),
        git_allowed_repositories="bank/example-checkout",
        git_allowed_branches="feature/*",
        queue_batch_size=batch_size,
        queue_lease_seconds=30,
        queue_retry_base_seconds=0.1,
        queue_max_attempts=2,
        llm_max_attempts=1,
        llm_retry_base_seconds=0,
        mcp_enabled=True,
        mcp_allowed_servers="local",
        mcp_retry_attempts=0,
        mcp_retry_base_seconds=0,
    )


def _report_bytes() -> bytes:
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


async def _new_worker(
    store: InMemoryWorkflowStore,
    queue: InMemoryJobQueue,
    settings: Settings,
) -> ExecutionWorker:
    pipeline = build_pipeline(store, settings)
    pipeline.evidence.artifact_source.add("artifact-7f3c-report", _report_bytes())
    return ExecutionWorker(
        store=store,
        queue=queue,
        settings=settings,
        worker_id="load-worker",
        evidence_service=pipeline.evidence.service,
        classification_service=pipeline.classification,
        investigation_service=pipeline.investigation,
    )


async def _seed(
    store: InMemoryWorkflowStore,
    queue: InMemoryJobQueue,
    count: int,
    *,
    prefix: str,
) -> list[UUID]:
    execution_ids: list[UUID] = []
    for index in range(count):
        event = FailureEvent.model_validate(
            valid_event_payload(
                event_id=str(uuid.uuid4()),
                run_id=f"{prefix}-{index}",
            )
        )
        created = await store.create_execution(
            event=event,
            correlation_id=f"{prefix}-{index}",
            actor_id="ci-webhook",
            job_stage=JobStage.VALIDATE_EVENT,
            max_attempts=2,
        )
        queue.enqueue(created.execution.id, JobStage.VALIDATE_EVENT, max_attempts=2)
        execution_ids.append(created.execution.id)
    return execution_ids


async def _drain(worker: ExecutionWorker, queue: InMemoryJobQueue) -> int:
    processed = 0
    for _ in range(2_000):
        if await queue.depth() == 0:
            return processed
        handled = await worker.run_once()
        if handled == 0:
            return processed
        processed += handled
    raise AssertionError("worker did not drain the queue within the guard")


def _assert_pipeline_completed(
    store: InMemoryWorkflowStore,
    queue: InMemoryJobQueue,
    execution_ids: list[UUID],
    *,
    max_stage_jobs: int,
) -> None:
    for execution_id in execution_ids:
        execution = store.executions[execution_id]
        assert execution.status is ExecutionState.INVESTIGATING
        assert "classification.completed" in store.audit_actions(execution_id)
        assert "investigation.completed" in store.audit_actions(execution_id)
        stage_jobs = [job for job in queue.jobs.values() if job.execution_id == execution_id]
        assert len(stage_jobs) <= max_stage_jobs
        assert all(job.status is JobStatus.COMPLETED for job in stage_jobs)
        assert len(store.audit_events(execution_id)) <= _MAX_AUDITS_PER_EXECUTION


async def test_sustained_load_drains_every_execution_without_dead_letters() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    settings = _settings(batch_size=20)
    worker = await _new_worker(store, queue, settings)
    execution_ids = await _seed(store, queue, _LOADS, prefix="load")

    started = time.monotonic()
    processed = await _drain(worker, queue)
    elapsed = time.monotonic() - started

    assert processed >= _LOADS * _MAX_STAGE_JOBS
    assert await queue.depth() == 0
    _assert_pipeline_completed(store, queue, execution_ids, max_stage_jobs=_MAX_STAGE_JOBS)
    assert len(queue.jobs) == _LOADS * _MAX_STAGE_JOBS
    assert not [job for job in queue.jobs.values() if job.status is JobStatus.DEAD_LETTER]
    # A generous ceiling: this catches pathological slowdowns, not machine noise.
    assert elapsed < 60.0
    assert _LOADS / elapsed > 0.5

    # A drained queue must stay drained and must not duplicate work.
    jobs_before = len(queue.jobs)
    audits_before = len(store.audits)
    assert await worker.run_once() == 0
    assert await queue.depth() == 0
    assert len(queue.jobs) == jobs_before
    assert len(store.audits) == audits_before


async def test_soak_cycles_do_not_grow_per_execution_work() -> None:
    store = InMemoryWorkflowStore()
    queue = InMemoryJobQueue()
    settings = _settings(batch_size=4)
    worker = await _new_worker(store, queue, settings)

    audit_counts: list[int] = []
    total_executions = 0
    for round_index in range(_SOAK_ROUNDS):
        execution_ids = await _seed(
            store,
            queue,
            _CASES_PER_SOAK_ROUND,
            prefix=f"soak-{round_index}",
        )
        await _drain(worker, queue)
        _assert_pipeline_completed(
            store,
            queue,
            execution_ids,
            max_stage_jobs=_MAX_STAGE_JOBS,
        )
        audit_counts.extend(len(store.audit_events(item)) for item in execution_ids)
        total_executions += len(execution_ids)
        assert await queue.depth() == 0

    assert total_executions == _SOAK_ROUNDS * _CASES_PER_SOAK_ROUND
    assert max(audit_counts) <= _MAX_AUDITS_PER_EXECUTION
    assert len(audit_counts) == total_executions
    # Work per execution is stable from the first round to the last.
    assert max(audit_counts) == min(audit_counts)
    assert len(queue.jobs) == total_executions * _MAX_STAGE_JOBS
    idempotency_keys = [job.idempotency_key for job in queue.jobs.values()]
    assert len(idempotency_keys) == len(set(idempotency_keys))
    assert not [job for job in queue.jobs.values() if job.status is JobStatus.DEAD_LETTER]


def test_load_settings_are_bounded() -> None:
    settings = _settings(batch_size=20)

    assert isinstance(settings, Settings)
    payload: dict[str, Any] = {
        "queue_batch_size": settings.queue_batch_size,
        "mcp_enabled": settings.mcp_enabled,
    }
    assert payload["queue_batch_size"] == 20
    assert payload["mcp_enabled"] is True
