"""Bounded LLM gateway.

The gateway owns every safety control around a provider call: redaction before
submission, request/response size limits, rate limiting, timeout, bounded
retries, token/cost accounting, and schema validation. Providers are thin,
replaceable adapters. Raw prompts and responses are never logged or audited.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from pydantic import ValidationError

from test_resolution.config.settings import Settings
from test_resolution.domain.errors import (
    LlmBudgetExceededError,
    LlmInputTooLargeError,
    LlmOutputError,
    LlmPermanentError,
    LlmTransientError,
    LlmUnavailableError,
)
from test_resolution.domain.llm import (
    ClassificationPrompt,
    root_cause_response_schema,
)
from test_resolution.domain.models import RootCauseAssessment
from test_resolution.domain.redaction import RedactionFinding, Redactor
from test_resolution.observability import get_metrics, span
from test_resolution.ports.llm import LlmBudgetStore, LlmProvider, LlmRequest

_RATE_WINDOW_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class StructuredLlmResult:
    """Validated model output plus non-sensitive audit metadata."""

    assessment: RootCauseAssessment
    prompt_version: str
    model: str
    attempts: int
    prompt_hash: str
    response_hash: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    redaction_findings: tuple[RedactionFinding, ...]


class SlidingWindowRateLimiter:
    """Process-local sliding-window limiter.

    A deployment with several workers needs a shared limiter (for example at the
    egress gateway). This local limiter still prevents a single worker from
    exceeding the approved request rate.
    """

    def __init__(
        self,
        *,
        limit: int,
        window_seconds: float = _RATE_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if limit < 1:
            msg = "rate limit must be at least one request"
            raise ValueError(msg)
        if window_seconds <= 0:
            msg = "rate-limit window must be positive"
            raise ValueError(msg)
        self._limit = limit
        self._window = window_seconds
        self._clock = clock
        self._sleep = sleep
        self._events: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = self._clock()
                while self._events and now - self._events[0] >= self._window:
                    self._events.popleft()
                if len(self._events) < self._limit:
                    self._events.append(now)
                    return
                wait = self._window - (now - self._events[0])
                await self._sleep(max(wait, 0.001))


class LlmGateway:
    """Validate and account for one structured classification call."""

    def __init__(
        self,
        *,
        provider: LlmProvider,
        budget_store: LlmBudgetStore,
        settings: Settings,
        redactor: Redactor | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._provider = provider
        self._budget_store = budget_store
        self._settings = settings
        # Submission redaction is a hard control: never send unredacted evidence
        # to a model, even if local storage redaction was disabled.
        self._redactor = redactor or Redactor(enabled=True)
        self._sleep = sleep
        self._limiter = SlidingWindowRateLimiter(
            limit=settings.llm_max_requests_per_minute,
            sleep=sleep,
        )

    async def classify(
        self,
        *,
        execution_id: UUID,
        prompt: ClassificationPrompt,
    ) -> StructuredLlmResult:
        """Run a bounded, redacted, schema-validated classification call."""

        redacted = self._redactor.redact_text(prompt.user_prompt)
        if len(redacted.text) > self._settings.llm_max_prompt_chars:
            msg = "classification prompt exceeds the configured size limit"
            raise LlmInputTooLargeError(msg)

        prompt_hash = hashlib.sha256(redacted.text.encode("utf-8")).hexdigest()
        schema = root_cause_response_schema()
        last_error: Exception | None = None

        for attempt in range(1, self._settings.llm_max_attempts + 1):
            await self._limiter.acquire()
            reserved = await self._budget_store.reserve_llm_call(
                execution_id,
                max_calls=self._settings.llm_max_calls_per_execution,
                max_cost=self._settings.llm_max_cost_per_execution,
            )
            if not reserved:
                msg = "per-execution LLM budget is exhausted"
                raise LlmBudgetExceededError(msg)

            request = LlmRequest(
                model=self._settings.llm_model,
                system_prompt=prompt.system_prompt,
                user_prompt=redacted.text,
                prompt_version=prompt.prompt_version,
                max_output_tokens=self._settings.llm_max_output_tokens,
                response_schema=schema,
                evidence_ids=prompt.evidence_ids,
            )

            provider_name = self._settings.llm_provider
            model_name = request.model
            attempt_started = time.monotonic()

            try:
                async with span(
                    "llm.complete",
                    attributes={
                        "llm.provider": provider_name,
                        "llm.model": model_name,
                        "llm.attempt": attempt,
                    },
                ):
                    response = await asyncio.wait_for(
                        self._provider.complete(request),
                        timeout=self._settings.llm_timeout_seconds,
                    )
            except LlmPermanentError as exc:
                self._record_request(
                    status="permanent_error", model=model_name, started=attempt_started
                )
                msg = "the model provider rejected the request"
                raise LlmUnavailableError(msg) from exc
            except (LlmTransientError, TimeoutError) as exc:
                self._record_request(
                    status="timeout" if isinstance(exc, TimeoutError) else "error",
                    model=model_name,
                    started=attempt_started,
                )
                last_error = LlmUnavailableError("the model provider was unavailable")
            except Exception:
                # An adapter bug or an unclassified transport error must not
                # escape as a workflow crash. Treat it as transient and retry
                # within the bounded budget.
                self._record_request(status="error", model=model_name, started=attempt_started)
                last_error = LlmUnavailableError("the model provider failed")
            else:
                cost = self._cost_usd(response.prompt_tokens, response.completion_tokens)
                await self._budget_store.record_llm_cost(execution_id, cost)
                resolved_model = response.model or self._settings.llm_model
                get_metrics().record_llm_tokens(
                    provider=provider_name,
                    model=resolved_model,
                    prompt_tokens=response.prompt_tokens,
                    completion_tokens=response.completion_tokens,
                )
                get_metrics().record_llm_cost(
                    provider=provider_name,
                    model=resolved_model,
                    cost_usd=cost,
                )

                if len(response.text) > self._settings.llm_max_response_chars:
                    self._record_request(
                        status="invalid_output", model=model_name, started=attempt_started
                    )
                    last_error = LlmOutputError("model response exceeds the configured size limit")
                else:
                    try:
                        assessment = RootCauseAssessment.model_validate_json(response.text)
                    except (ValidationError, ValueError):
                        self._record_request(
                            status="invalid_output", model=model_name, started=attempt_started
                        )
                        last_error = LlmOutputError("model response does not match the schema")
                    else:
                        self._record_request(
                            status="success", model=model_name, started=attempt_started
                        )
                        return StructuredLlmResult(
                            assessment=assessment,
                            prompt_version=prompt.prompt_version,
                            model=resolved_model,
                            attempts=attempt,
                            prompt_hash=prompt_hash,
                            response_hash=hashlib.sha256(response.text.encode("utf-8")).hexdigest(),
                            prompt_tokens=max(response.prompt_tokens, 0),
                            completion_tokens=max(response.completion_tokens, 0),
                            cost_usd=cost,
                            redaction_findings=redacted.findings,
                        )

            if attempt < self._settings.llm_max_attempts:
                await self._sleep(self._settings.llm_retry_base_seconds * (2 ** (attempt - 1)))

        if isinstance(last_error, LlmOutputError):
            raise last_error
        msg = "the model provider was unavailable after bounded retries"
        raise LlmUnavailableError(msg) from last_error

    def _record_request(self, *, status: str, model: str, started: float) -> None:
        get_metrics().record_llm_request(
            provider=self._settings.llm_provider,
            model=model,
            status=status,
            duration_seconds=time.monotonic() - started,
        )

    def _cost_usd(self, prompt_tokens: int, completion_tokens: int) -> float:
        prompt = max(prompt_tokens, 0)
        completion = max(completion_tokens, 0)
        return (
            prompt / 1000.0 * self._settings.llm_input_cost_per_1k_tokens
            + completion / 1000.0 * self._settings.llm_output_cost_per_1k_tokens
        )
