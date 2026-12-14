"""MCP tool-service test harness built from in-memory ports."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from test_resolution.application.tools import ToolInvocationService
from test_resolution.config.settings import Settings
from test_resolution.domain.tools import ToolRegistry, build_default_registry
from test_resolution.ports.mcp import McpCallResult
from tests.support.fakes import InMemoryWorkflowStore


@dataclass(slots=True)
class FakeMcpClient:
    """MCP client whose responses and failures are scripted by a test.

    Each entry is either a payload mapping or an exception instance. Entries are
    consumed in order; when the queue is empty :attr:`default_payload` is used.
    """

    responses: list[Any] = field(default_factory=list)
    default_payload: Mapping[str, Any] | None = None
    calls: list[tuple[str, str, Mapping[str, Any]]] = field(default_factory=list)
    closed: bool = False

    async def call_tool(
        self,
        *,
        execution_id: UUID,
        server: str,
        tool: str,
        arguments: Mapping[str, Any],
    ) -> McpCallResult:
        del execution_id
        self.calls.append((server, tool, dict(arguments)))
        if self.responses:
            outcome = self.responses.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            payload = outcome
        elif self.default_payload is not None:
            payload = self.default_payload
        else:
            payload = {"summary": "no results", "records": [], "truncated": False}
        return McpCallResult(server=server, tool=tool, payload=payload)

    async def aclose(self) -> None:
        self.closed = True


@dataclass(slots=True)
class ToolHarness:
    registry: ToolRegistry
    client: FakeMcpClient
    service: ToolInvocationService


async def _no_sleep(seconds: float) -> None:
    del seconds


def build_tool_service(
    store: InMemoryWorkflowStore,
    settings: Settings,
    *,
    client: FakeMcpClient | None = None,
) -> ToolHarness:
    registry = build_default_registry(
        timeout_seconds=settings.mcp_timeout_seconds,
        max_response_bytes=settings.mcp_max_response_bytes,
    )
    resolved_client = client or FakeMcpClient()
    service = ToolInvocationService(
        registry=registry,
        client=resolved_client,
        store=store,
        audit_store=store,
        settings=settings,
        actor_id="tool-test",
        sleep=_no_sleep,
    )
    return ToolHarness(registry=registry, client=resolved_client, service=service)
