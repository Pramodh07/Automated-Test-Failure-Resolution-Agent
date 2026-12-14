"""LLM provider and per-execution budget ports.

A provider performs exactly one network call. Retries, timeouts, redaction,
schema validation and budgets live in the gateway so every adapter shares the
same safety envelope.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class LlmRequest:
    """One provider call. Prompts are already redacted by the gateway."""

    model: str
    system_prompt: str
    user_prompt: str
    prompt_version: str
    max_output_tokens: int
    response_schema: Mapping[str, Any] | None = None
    temperature: float = 0.0
    evidence_ids: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class LlmResponse:
    """Provider output and token accounting.

    ``text`` is untrusted and is validated by the gateway before use.
    """

    text: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0


class LlmProvider(Protocol):
    """Approved provider adapter.

    Implementations must raise :class:`~test_resolution.domain.errors.LlmTransientError`
    for retryable failures and
    :class:`~test_resolution.domain.errors.LlmPermanentError` otherwise. They
    must never log or include prompt/response content in exceptions.
    """

    async def complete(self, request: LlmRequest) -> LlmResponse: ...


class LlmBudgetStore(Protocol):
    """Durable per-execution call and cost accounting."""

    async def reserve_llm_call(
        self,
        execution_id: UUID,
        *,
        max_calls: int,
        max_cost: float,
    ) -> bool:
        """Atomically reserve one call if both budgets allow it."""
        ...

    async def record_llm_cost(self, execution_id: UUID, cost_usd: float) -> None:
        """Add the actual cost of a completed call to the execution."""
        ...
