"""Unit tests for the bounded LLM gateway."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import pytest

from test_resolution.application.llm_gateway import LlmGateway, SlidingWindowRateLimiter
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import FailureCategory, JobStage
from test_resolution.domain.errors import (
    LlmBudgetExceededError,
    LlmInputTooLargeError,
    LlmOutputError,
    LlmPermanentError,
    LlmTransientError,
    LlmUnavailableError,
)
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.llm import ClassificationPrompt
from test_resolution.ports.llm import LlmRequest, LlmResponse
from tests.support.fakes import InMemoryWorkflowStore, valid_event_payload
from tests.support.llm import FakeLlmProvider, classification_json


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": AppEnvironment.TEST,
        "llm_model": "test-model",
        "llm_max_attempts": 2,
        "llm_retry_base_seconds": 0.0,
        "llm_max_requests_per_minute": 1_000,
        "llm_max_prompt_chars": 10_000,
        "llm_max_response_chars": 10_000,
        "llm_max_output_tokens": 500,
        "llm_max_calls_per_execution": 5,
        "llm_max_cost_per_execution": 10.0,
        "llm_input_cost_per_1k_tokens": 1.0,
        "llm_output_cost_per_1k_tokens": 2.0,
        "llm_max_evidence_chars_total": 5_000,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


async def seed_execution(store: InMemoryWorkflowStore) -> UUID:
    event = FailureEvent.model_validate(valid_event_payload())
    result = await store.create_execution(
        event=event,
        correlation_id="gateway-correlation",
        actor_id="test",
        job_stage=JobStage.VALIDATE_EVENT,
        max_attempts=3,
    )
    return result.execution.id


def make_prompt(
    *,
    text: str = "Analyze this failure.",
    evidence_ids: tuple[str, ...] = ("evidence-1",),
) -> ClassificationPrompt:
    return ClassificationPrompt(
        system_prompt="You are a classifier.",
        user_prompt=text,
        prompt_version="classification.v1",
        evidence_ids=evidence_ids,
    )


async def make_gateway(
    provider: Any,
    *,
    settings: Settings | None = None,
) -> tuple[LlmGateway, InMemoryWorkflowStore, UUID]:
    resolved = settings or make_settings()
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    gateway = LlmGateway(provider=provider, budget_store=store, settings=resolved)
    return gateway, store, execution_id


async def test_valid_response_is_returned_and_cost_is_recorded() -> None:
    provider = FakeLlmProvider()
    gateway, store, execution_id = await make_gateway(provider)

    result = await gateway.classify(execution_id=execution_id, prompt=make_prompt())

    assert result.assessment.category is FailureCategory.APPLICATION_BUG
    assert result.attempts == 1
    assert len(result.prompt_hash) == 64
    assert len(result.response_hash) == 64
    assert result.cost_usd > 0
    execution = store.executions[execution_id]
    assert execution.llm_call_count == 1
    assert execution.llm_cost_usd == pytest.approx(result.cost_usd)


async def test_invalid_output_is_retried_then_rejected() -> None:
    provider = FakeLlmProvider(["not-json", "still-not-json"])
    gateway, store, execution_id = await make_gateway(provider)

    with pytest.raises(LlmOutputError):
        await gateway.classify(execution_id=execution_id, prompt=make_prompt())

    assert len(provider.requests) == 2
    assert store.executions[execution_id].llm_call_count == 2


async def test_transient_error_is_retried_then_succeeds() -> None:
    provider = FakeLlmProvider(
        [
            LlmTransientError("temporary"),
            classification_json(evidence_ids=("evidence-1",)),
        ]
    )
    gateway, _, execution_id = await make_gateway(provider)

    result = await gateway.classify(execution_id=execution_id, prompt=make_prompt())

    assert result.attempts == 2
    assert len(provider.requests) == 2


async def test_permanent_error_is_not_retried() -> None:
    provider = FakeLlmProvider(
        [
            LlmPermanentError("rejected"),
            classification_json(evidence_ids=("evidence-1",)),
        ]
    )
    gateway, _, execution_id = await make_gateway(provider)

    with pytest.raises(LlmUnavailableError):
        await gateway.classify(execution_id=execution_id, prompt=make_prompt())

    assert len(provider.requests) == 1


async def test_timeout_is_bounded() -> None:
    class SlowProvider:
        async def complete(self, request: LlmRequest) -> LlmResponse:
            await asyncio.sleep(1)
            return LlmResponse(text="{}", model=request.model)

    gateway, _, execution_id = await make_gateway(
        SlowProvider(),
        settings=make_settings(llm_timeout_seconds=0.01, llm_max_attempts=1),
    )

    with pytest.raises(LlmUnavailableError):
        await gateway.classify(execution_id=execution_id, prompt=make_prompt())


async def test_oversized_prompt_is_rejected_before_the_provider_is_called() -> None:
    provider = FakeLlmProvider()
    gateway, _, execution_id = await make_gateway(
        provider,
        settings=make_settings(
            llm_max_prompt_chars=1_000,
            llm_max_evidence_chars_total=1_000,
        ),
    )

    with pytest.raises(LlmInputTooLargeError):
        await gateway.classify(
            execution_id=execution_id,
            prompt=make_prompt(text="x" * 2_000),
        )

    assert provider.requests == []


async def test_oversized_response_is_rejected() -> None:
    provider = FakeLlmProvider(["x" * 20_000])
    gateway, _, execution_id = await make_gateway(
        provider,
        settings=make_settings(
            llm_max_response_chars=1_000,
            llm_max_cost_per_execution=100.0,
            llm_max_attempts=1,
        ),
    )

    with pytest.raises(LlmOutputError):
        await gateway.classify(execution_id=execution_id, prompt=make_prompt())


async def test_call_budget_blocks_a_retry() -> None:
    provider = FakeLlmProvider(
        [
            "not-json",
            classification_json(evidence_ids=("evidence-1",)),
        ]
    )
    gateway, store, execution_id = await make_gateway(
        provider,
        settings=make_settings(llm_max_calls_per_execution=1, llm_max_attempts=2),
    )

    with pytest.raises(LlmBudgetExceededError):
        await gateway.classify(execution_id=execution_id, prompt=make_prompt())

    assert len(provider.requests) == 1
    assert store.executions[execution_id].llm_call_count == 1


async def test_cost_budget_blocks_a_retry() -> None:
    class UsageProvider:
        def __init__(self) -> None:
            self.calls = 0

        async def complete(self, request: LlmRequest) -> LlmResponse:
            self.calls += 1
            return LlmResponse(
                text="not-json",
                model=request.model,
                prompt_tokens=1_000,
                completion_tokens=1_000,
            )

    provider = UsageProvider()
    gateway, store, execution_id = await make_gateway(
        provider,
        settings=make_settings(
            llm_max_cost_per_execution=0.5,
            llm_max_calls_per_execution=10,
            llm_max_attempts=2,
        ),
    )

    with pytest.raises(LlmBudgetExceededError):
        await gateway.classify(execution_id=execution_id, prompt=make_prompt())

    assert provider.calls == 1
    assert store.executions[execution_id].llm_cost_usd == pytest.approx(3.0)


async def test_secret_is_redacted_before_submission() -> None:
    provider = FakeLlmProvider()
    gateway, _, execution_id = await make_gateway(provider)

    result = await gateway.classify(
        execution_id=execution_id,
        prompt=make_prompt(text="Authorization: Bearer abcdefghijklmnop"),
    )

    submitted = provider.requests[0].user_prompt
    assert "abcdefghijklmnop" not in submitted
    assert "[REDACTED:" in submitted
    assert result.redaction_findings


async def test_rate_limiter_waits_for_a_slot() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    limiter = SlidingWindowRateLimiter(
        limit=1,
        window_seconds=60.0,
        clock=clock,
        sleep=sleep,
    )

    await limiter.acquire()
    await limiter.acquire()

    assert sleeps == [60.0]
