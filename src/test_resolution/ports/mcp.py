"""MCP client and tool-invocation persistence ports.

An MCP client performs exactly one protocol call. Authorization, argument
validation, budgets, timeouts, retries, redaction and output bounding live in
:mod:`test_resolution.application.tools`, so every adapter shares the same
safety envelope.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from test_resolution.domain.enums import AuthorizationDecision, ToolInvocationStatus


@dataclass(frozen=True, slots=True)
class McpCallResult:
    """Raw, untrusted result of one MCP tool call."""

    server: str
    tool: str
    payload: Mapping[str, Any]


class McpClient(Protocol):
    """Approved MCP transport.

    Implementations must raise
    :class:`~test_resolution.domain.errors.ToolTransientError` for retryable
    failures and :class:`~test_resolution.domain.errors.ToolPermanentError`
    otherwise. They must never log or include tool output in exceptions.
    """

    async def call_tool(
        self,
        *,
        execution_id: UUID,
        server: str,
        tool: str,
        arguments: Mapping[str, Any],
    ) -> McpCallResult: ...

    async def aclose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class ToolInvocationRecord:
    """Non-sensitive, attributable record of one tool invocation."""

    execution_id: UUID
    server_name: str
    tool_name: str
    actor_id: str
    arguments_hash: str
    authorization_decision: AuthorizationDecision
    status: ToolInvocationStatus
    duration_ms: int
    error_code: str | None = None
    response_hash: str | None = None
    output_bytes: int = 0
    truncated: bool = False


class ToolInvocationStore(Protocol):
    """Durable tool-invocation audit and per-execution call budget."""

    async def reserve_mcp_call(self, execution_id: UUID, *, max_calls: int) -> bool:
        """Atomically reserve one call if the execution still has budget."""
        ...

    async def record_invocation(self, record: ToolInvocationRecord) -> None:
        """Persist one invocation record."""
        ...
