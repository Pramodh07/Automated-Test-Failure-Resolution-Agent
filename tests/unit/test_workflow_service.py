"""Unit tests for the transition use case."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest

from test_resolution.application.workflow import TransitionService
from test_resolution.domain.enums import ActorType, ExecutionState, JobStage
from test_resolution.domain.errors import ExecutionNotFoundError
from test_resolution.domain.events import FailureEvent
from test_resolution.ports.repository import CreationResult, ExecutionRecord
from tests.support.fakes import InMemoryWorkflowStore, valid_event_payload


def make_service() -> tuple[TransitionService, InMemoryWorkflowStore]:
    store = InMemoryWorkflowStore()
    return TransitionService(store=store), store


async def create(store: InMemoryWorkflowStore) -> CreationResult:
    event = FailureEvent.model_validate(valid_event_payload())
    return await store.create_execution(
        event=event,
        correlation_id="transition-correlation",
        actor_id="ci-webhook",
        job_stage=JobStage.VALIDATE_EVENT,
        max_attempts=3,
    )


async def apply(
    service: TransitionService,
    execution_id: UUID,
    new_state: ExecutionState,
) -> ExecutionRecord:
    return await service.apply(
        execution_id=execution_id,
        new_state=new_state,
        actor_type=ActorType.SERVICE,
        actor_id="worker-test",
        reason="unit test transition",
        correlation_id="transition-correlation",
    )


async def test_unknown_execution_cannot_transition() -> None:
    service, _ = make_service()
    with pytest.raises(ExecutionNotFoundError):
        await apply(service, uuid4(), ExecutionState.VALIDATING_EVENT)


async def test_transition_to_current_state_is_a_noop() -> None:
    service, store = make_service()
    created = await create(store)

    record = await apply(service, created.execution.id, ExecutionState.RECEIVED)

    assert record.status is ExecutionState.RECEIVED
    assert store.audit_actions(created.execution.id) == ["execution.received"]


async def test_legal_transition_is_persisted_with_an_audit_record() -> None:
    service, store = make_service()
    created = await create(store)

    record = await apply(service, created.execution.id, ExecutionState.VALIDATING_EVENT)

    assert record.status is ExecutionState.VALIDATING_EVENT
    assert store.transitions(created.execution.id) == ["validating_event"]
