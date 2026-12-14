"""Unit tests for the MCP tool invocation security envelope."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any
from uuid import UUID

import pytest

from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import (
    AuthorizationDecision,
    JobStage,
    ToolInvocationStatus,
)
from test_resolution.domain.errors import (
    McpDisabledError,
    ToolArgumentError,
    ToolBudgetExceededError,
    ToolNotRegisteredError,
    ToolOutputError,
    ToolPermanentError,
    ToolServerNotAllowedError,
    ToolTransientError,
    ToolUnavailableError,
)
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.tools import LOCAL_SERVER, TOOL_LOG_SEARCH
from test_resolution.ports.mcp import McpCallResult
from tests.support.fakes import InMemoryWorkflowStore, valid_event_payload
from tests.support.mcp import FakeMcpClient, build_tool_service


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": AppEnvironment.TEST,
        "mcp_enabled": True,
        "mcp_allowed_servers": "local",
        "mcp_retry_attempts": 0,
        "mcp_retry_base_seconds": 0.0,
        "mcp_timeout_seconds": 5.0,
        "mcp_max_records": 10,
        "mcp_max_response_bytes": 10_000,
        "max_mcp_calls_per_execution": 5,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


async def seed_execution(store: InMemoryWorkflowStore) -> UUID:
    event = FailureEvent.model_validate(valid_event_payload())
    result = await store.create_execution(
        event=event,
        correlation_id="tool-correlation",
        actor_id="test",
        job_stage=JobStage.VALIDATE_EVENT,
        max_attempts=3,
    )
    return result.execution.id


def payload(summary: str = "Found 1 matching log line.", **overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "summary": summary,
        "records": [
            {
                "source": "evidence:abc",
                "line": 4,
                "snippet": "TimeoutError: the Pay button was not visible",
            }
        ],
        "truncated": False,
    }
    values.update(overrides)
    return values


async def test_allowed_tool_is_redacted_bounded_persisted_and_audited() -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    harness = build_tool_service(store, make_settings())
    harness.client.default_payload = payload()

    outcome = await harness.service.invoke(
        execution_id=execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_LOG_SEARCH,
        arguments={"query": "TimeoutError", "limit": 5},
    )

    assert outcome.output.records
    assert outcome.invocation.authorization_decision is AuthorizationDecision.ALLOW
    assert outcome.invocation.status is ToolInvocationStatus.SUCCESS
    assert outcome.invocation.response_hash is not None
    assert len(outcome.invocation.response_hash) == 64
    assert outcome.invocation.output_bytes > 0
    assert outcome.invocation.actor_id == "tool-test"
    assert store.executions[execution_id].mcp_call_count == 1
    assert len(store.tool_invocations) == 1
    audit = next(draft for draft in store.audits if draft.action == "tool.invoked")
    assert audit.decision == "allow"
    assert audit.actor_id == "tool-test"
    assert len(audit.metadata["arguments_hash"]) == 64
    assert "TimeoutError" not in str(audit.metadata)
    assert harness.client.calls == [
        (LOCAL_SERVER, TOOL_LOG_SEARCH, {"query": "TimeoutError", "limit": 5})
    ]


async def test_disabled_mcp_rejects_before_any_side_effect() -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    harness = build_tool_service(store, make_settings(mcp_enabled=False))

    with pytest.raises(McpDisabledError):
        await harness.service.invoke(
            execution_id=execution_id,
            server=LOCAL_SERVER,
            tool=TOOL_LOG_SEARCH,
            arguments={"query": "timeout"},
        )

    assert store.executions[execution_id].mcp_call_count == 0
    assert store.tool_invocations == []
    assert harness.client.calls == []


async def test_server_outside_the_allowlist_is_denied_and_recorded() -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    harness = build_tool_service(store, make_settings(mcp_allowed_servers="repo"))

    with pytest.raises(ToolServerNotAllowedError):
        await harness.service.invoke(
            execution_id=execution_id,
            server=LOCAL_SERVER,
            tool=TOOL_LOG_SEARCH,
            arguments={"query": "timeout"},
        )

    assert store.tool_invocations[0].status is ToolInvocationStatus.DENIED
    assert store.tool_invocations[0].authorization_decision is AuthorizationDecision.DENY
    assert store.executions[execution_id].mcp_call_count == 0
    assert harness.client.calls == []


async def test_unregistered_tool_is_denied_and_recorded() -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    harness = build_tool_service(store, make_settings())

    with pytest.raises(ToolNotRegisteredError):
        await harness.service.invoke(
            execution_id=execution_id,
            server=LOCAL_SERVER,
            tool="shell_exec",
            arguments={"command": "rm -rf /"},
        )

    record = store.tool_invocations[0]
    assert record.tool_name == "shell_exec"
    assert record.status is ToolInvocationStatus.DENIED
    assert "command" not in str(store.audits[-1].metadata)


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"query": ""},
        {"query": "timeout", "limit": 0},
        {"query": "timeout", "extra": "unexpected"},
    ],
)
async def test_invalid_arguments_are_rejected_before_the_adapter(
    arguments: dict[str, Any],
) -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    harness = build_tool_service(store, make_settings())

    with pytest.raises(ToolArgumentError):
        await harness.service.invoke(
            execution_id=execution_id,
            server=LOCAL_SERVER,
            tool=TOOL_LOG_SEARCH,
            arguments=arguments,
        )

    assert store.tool_invocations[0].status is ToolInvocationStatus.DENIED
    assert store.tool_invocations[0].error_code == ToolArgumentError.code
    assert store.executions[execution_id].mcp_call_count == 0
    assert harness.client.calls == []


async def test_per_execution_budget_is_atomic() -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    harness = build_tool_service(store, make_settings(max_mcp_calls_per_execution=1))

    await harness.service.invoke(
        execution_id=execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_LOG_SEARCH,
        arguments={"query": "timeout"},
    )
    with pytest.raises(ToolBudgetExceededError):
        await harness.service.invoke(
            execution_id=execution_id,
            server=LOCAL_SERVER,
            tool=TOOL_LOG_SEARCH,
            arguments={"query": "timeout"},
        )

    assert store.executions[execution_id].mcp_call_count == 1
    assert store.tool_invocations[-1].error_code == ToolBudgetExceededError.code


async def test_transient_failure_is_retried_within_the_budget() -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    client = FakeMcpClient(
        responses=[ToolTransientError("temporary outage"), payload()],
    )
    harness = build_tool_service(
        store,
        make_settings(mcp_retry_attempts=1, mcp_retry_base_seconds=0),
        client=client,
    )

    outcome = await harness.service.invoke(
        execution_id=execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_LOG_SEARCH,
        arguments={"query": "timeout"},
    )

    assert outcome.invocation.status is ToolInvocationStatus.SUCCESS
    assert len(client.calls) == 2
    assert store.executions[execution_id].mcp_call_count == 1


async def test_permanent_failure_is_not_retried() -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    client = FakeMcpClient(responses=[ToolPermanentError("denied"), payload()])
    harness = build_tool_service(
        store,
        make_settings(mcp_retry_attempts=2, mcp_retry_base_seconds=0),
        client=client,
    )

    with pytest.raises(ToolUnavailableError):
        await harness.service.invoke(
            execution_id=execution_id,
            server=LOCAL_SERVER,
            tool=TOOL_LOG_SEARCH,
            arguments={"query": "timeout"},
        )

    assert len(client.calls) == 1
    record = store.tool_invocations[-1]
    assert record.status is ToolInvocationStatus.ERROR
    assert record.error_code == ToolPermanentError.code


async def test_outage_exhausts_bounded_retries() -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    client = FakeMcpClient(
        responses=[
            ToolTransientError("down"),
            ToolTransientError("still down"),
            ToolTransientError("gone"),
        ]
    )
    harness = build_tool_service(
        store,
        make_settings(mcp_retry_attempts=2, mcp_retry_base_seconds=0),
        client=client,
    )

    with pytest.raises(ToolUnavailableError):
        await harness.service.invoke(
            execution_id=execution_id,
            server=LOCAL_SERVER,
            tool=TOOL_LOG_SEARCH,
            arguments={"query": "timeout"},
        )

    assert len(client.calls) == 3
    assert store.tool_invocations[-1].status is ToolInvocationStatus.ERROR


class SleepingClient:
    async def call_tool(
        self,
        *,
        execution_id: UUID,
        server: str,
        tool: str,
        arguments: Mapping[str, Any],
    ) -> McpCallResult:
        del execution_id, server, tool, arguments
        await asyncio.sleep(0.2)
        return McpCallResult(server=LOCAL_SERVER, tool=TOOL_LOG_SEARCH, payload=payload())

    async def aclose(self) -> None:
        return None


async def test_timed_out_tool_is_recorded_as_a_timeout() -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    harness = build_tool_service(
        store,
        make_settings(mcp_timeout_seconds=0.01, mcp_retry_attempts=0),
        client=SleepingClient(),  # type: ignore[arg-type]
    )

    with pytest.raises(ToolUnavailableError):
        await harness.service.invoke(
            execution_id=execution_id,
            server=LOCAL_SERVER,
            tool=TOOL_LOG_SEARCH,
            arguments={"query": "timeout"},
        )

    assert store.tool_invocations[-1].status is ToolInvocationStatus.TIMEOUT


async def test_malformed_tool_output_is_rejected() -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    client = FakeMcpClient(responses=[{"summary": "", "records": "not-a-list"}])
    harness = build_tool_service(store, make_settings(), client=client)

    with pytest.raises(ToolOutputError):
        await harness.service.invoke(
            execution_id=execution_id,
            server=LOCAL_SERVER,
            tool=TOOL_LOG_SEARCH,
            arguments={"query": "timeout"},
        )

    assert store.tool_invocations[-1].error_code == ToolOutputError.code


async def test_unclassified_adapter_failure_fails_closed() -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    client = FakeMcpClient(responses=[RuntimeError("adapter bug")])
    harness = build_tool_service(store, make_settings(), client=client)

    with pytest.raises(ToolUnavailableError):
        await harness.service.invoke(
            execution_id=execution_id,
            server=LOCAL_SERVER,
            tool=TOOL_LOG_SEARCH,
            arguments={"query": "timeout"},
        )

    assert store.tool_invocations[-1].error_code == "tool_error"


async def test_output_is_redacted_and_truncated_to_the_response_budget() -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    records = [
        {
            "source": f"evidence:{index}",
            "line": index,
            "snippet": ("password=supersecret customer jane.doe@example.com " + "x" * 400),
        }
        for index in range(5)
    ]
    client = FakeMcpClient(
        responses=[
            payload(summary="Found password=supersecret for jane.doe@example.com", records=records)
        ]
    )
    harness = build_tool_service(
        store,
        make_settings(mcp_max_records=2, mcp_max_response_bytes=1_000),
        client=client,
    )

    outcome = await harness.service.invoke(
        execution_id=execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_LOG_SEARCH,
        arguments={"query": "timeout"},
    )

    assert outcome.output.truncated is True
    assert len(outcome.output.records) <= 1
    assert outcome.invocation.truncated is True
    assert "supersecret" not in outcome.output.model_dump_json()
    assert "jane.doe@example.com" not in outcome.output.model_dump_json()
    assert "[REDACTED:" in outcome.output.model_dump_json()
    assert "supersecret" not in str(store.audits[-1].metadata)
