"""Human review decision tests: identity, credentials and state transitions."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import pytest
from pydantic import SecretStr

from test_resolution.application.decisions import HumanDecisionService
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.decisions import HumanDecision, validate_actor_id
from test_resolution.domain.enums import (
    ActorType,
    ExecutionState,
    FailureCategory,
    JobStage,
)
from test_resolution.domain.errors import (
    HumanDecisionDisabledError,
    HumanDecisionIdentityError,
    HumanDecisionStateError,
)
from test_resolution.domain.events import FailureEvent
from tests.support.fakes import InMemoryWorkflowStore, valid_event_payload

CLOCK = datetime(2026, 1, 1, tzinfo=UTC)
TOKEN = "human-decision-token"


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "app_env": AppEnvironment.TEST,
        "human_decisions_enabled": True,
        "human_decision_token": SecretStr(TOKEN),
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


async def seed(
    store: InMemoryWorkflowStore,
    status: ExecutionState = ExecutionState.HUMAN_REVIEW,
) -> UUID:
    event = FailureEvent.model_validate(valid_event_payload())
    result = await store.create_execution(
        event=event,
        correlation_id="decision-test",
        actor_id="ci",
        job_stage=JobStage.VALIDATE_EVENT,
        max_attempts=3,
    )
    execution = replace(
        result.execution,
        status=status,
        failure_category=FailureCategory.APPLICATION_BUG,
        confidence=0.9,
        pr_reference="https://git.example.invalid/bank/example-checkout/pull/7",
    )
    store.executions[execution.id] = execution
    return execution.id


async def test_approval_records_the_human_decision() -> None:
    store = InMemoryWorkflowStore()
    service = HumanDecisionService(store=store, settings=make_settings(), clock=lambda: CLOCK)
    execution_id = await seed(store)

    record = await service.decide(
        execution_id,
        actor_id="alice.reviewer",
        decision=HumanDecision.APPROVE,
        rationale="Reviewed the diff and the passing validation report.",
    )

    assert record.status is ExecutionState.APPROVED
    events = store.audit_events(execution_id)
    decision_events = [event for event in events if event.action == "human.decision_recorded"]
    assert len(decision_events) == 1
    event = decision_events[0]
    assert event.actor_type is ActorType.HUMAN
    assert event.actor_id == "alice.reviewer"
    assert event.decision == "approve"
    assert len(event.metadata["rationale_hash"]) == 64
    assert "Reviewed the diff" in event.metadata["rationale"]


@pytest.mark.parametrize(
    ("decision", "expected"),
    [
        (HumanDecision.REJECT, ExecutionState.CHANGES_REQUESTED),
        (HumanDecision.CLOSE, ExecutionState.CLOSED),
    ],
)
async def test_reject_and_close_map_to_terminal_states(
    decision: HumanDecision,
    expected: ExecutionState,
) -> None:
    store = InMemoryWorkflowStore()
    service = HumanDecisionService(store=store, settings=make_settings(), clock=lambda: CLOCK)
    execution_id = await seed(store)

    record = await service.decide(
        execution_id,
        actor_id="bob.reviewer",
        decision=decision,
        rationale="The change needs more evidence before merge.",
    )

    assert record.status is expected


async def test_service_identity_cannot_approve() -> None:
    store = InMemoryWorkflowStore()
    service = HumanDecisionService(store=store, settings=make_settings(), clock=lambda: CLOCK)
    execution_id = await seed(store)

    with pytest.raises(HumanDecisionIdentityError):
        await service.decide(
            execution_id,
            actor_id="service:agent",
            decision=HumanDecision.APPROVE,
            rationale="I approve my own work.",
        )
    assert store.executions[execution_id].status is ExecutionState.HUMAN_REVIEW


@pytest.mark.parametrize(
    "actor",
    ["agent-runner", "system", "worker-1", "ci-bot", "API-client", "", "bad actor!"],
)
def test_reserved_and_malformed_identities_are_rejected(actor: str) -> None:
    with pytest.raises(ValueError):
        validate_actor_id(actor)


async def test_decision_requires_human_review_state() -> None:
    store = InMemoryWorkflowStore()
    service = HumanDecisionService(store=store, settings=make_settings(), clock=lambda: CLOCK)
    execution_id = await seed(store, ExecutionState.PR_READY)

    with pytest.raises(HumanDecisionStateError):
        await service.decide(
            execution_id,
            actor_id="alice.reviewer",
            decision=HumanDecision.APPROVE,
            rationale="Looks fine to me.",
        )


async def test_disabled_decisions_fail_closed() -> None:
    store = InMemoryWorkflowStore()
    service = HumanDecisionService(
        store=store,
        settings=make_settings(human_decisions_enabled=False),
        clock=lambda: CLOCK,
    )
    execution_id = await seed(store)

    with pytest.raises(HumanDecisionDisabledError):
        await service.decide(
            execution_id,
            actor_id="alice.reviewer",
            decision=HumanDecision.APPROVE,
            rationale="Looks fine to me.",
        )


def test_human_decisions_require_a_dedicated_token() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="HUMAN_DECISION_TOKEN"):
        Settings(
            _env_file=None,
            app_env=AppEnvironment.TEST,
            human_decisions_enabled=True,
        )


def test_staging_requires_distinct_human_token() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="HUMAN_DECISION_TOKEN"):
        Settings(
            _env_file=None,
            app_env=AppEnvironment.STAGING,
            api_auth_token=SecretStr("shared"),
            api_evidence_read_token=SecretStr("evidence"),
            ci_webhook_secret=SecretStr("secret"),
            git_allowed_repositories="bank/example-checkout",
            git_allowed_branches="main",
            human_decisions_enabled=True,
            human_decision_token=SecretStr("shared"),
        )
