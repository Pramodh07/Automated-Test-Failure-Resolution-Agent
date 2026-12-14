"""Unit tests for the deterministic investigation use case."""

from __future__ import annotations

import hashlib
from typing import Any
from uuid import UUID

import pytest

from test_resolution.application.investigation import InvestigationService
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import JobStage
from test_resolution.domain.errors import ToolTransientError, ToolUnavailableError
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.tools import TOOL_LOG_SEARCH, TOOL_RUNBOOK_SEARCH
from tests.support.fakes import InMemoryWorkflowStore, valid_event_payload
from tests.support.mcp import FakeMcpClient, build_tool_service


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": AppEnvironment.TEST,
        "mcp_enabled": True,
        "mcp_allowed_servers": "local",
        "mcp_retry_attempts": 0,
        "mcp_retry_base_seconds": 0.0,
        "mcp_max_records": 50,
        "max_mcp_calls_per_execution": 10,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


async def seed_execution(
    store: InMemoryWorkflowStore,
    *,
    error_type: str = "TimeoutError",
) -> UUID:
    event = FailureEvent.model_validate(
        valid_event_payload(
            failed_tests=[
                {
                    "test_id": "checkout.spec.ts::checkout succeeds",
                    "file": "tests/checkout.spec.ts",
                    "project": "chromium",
                    "retry": 0,
                    "error_type": error_type,
                    "error_summary": "Expected locator to become visible",
                }
            ]
        )
    )
    result = await store.create_execution(
        event=event,
        correlation_id="investigation-correlation",
        actor_id="test",
        job_stage=JobStage.INVESTIGATE,
        max_attempts=3,
    )
    return result.execution.id


def build_service(
    store: InMemoryWorkflowStore,
    settings: Settings,
    client: FakeMcpClient | None = None,
) -> tuple[InvestigationService, FakeMcpClient]:
    tool = build_tool_service(store, settings, client=client)
    service = InvestigationService(
        store=store,
        tools=tool.service,
        settings=settings,
        actor_id="investigation-test",
    )
    return service, tool.client


async def test_investigation_runs_approved_tools_with_a_derived_query() -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    client = FakeMcpClient(
        default_payload={
            "summary": "Found 1 matching line.",
            "records": [{"source": "evidence:1", "line": 2, "snippet": "TimeoutError: visible"}],
            "truncated": False,
        }
    )
    service, client = build_service(store, make_settings(), client)

    result = await service.investigate(execution_id)

    assert [call[1] for call in client.calls] == [TOOL_LOG_SEARCH, TOOL_RUNBOOK_SEARCH]
    assert all(call[2]["query"] == "TimeoutError" for call in client.calls)
    assert result.query_hash == hashlib.sha256(b"TimeoutError").hexdigest()
    assert len(result.log.output.records) == 1
    assert len(result.runbook.output.records) == 1
    assert store.executions[execution_id].mcp_call_count == 2
    assert {record.actor_id for record in store.tool_invocations} == {"investigation-test"}

    audit = next(draft for draft in store.audits if draft.action == "investigation.completed")
    assert "TimeoutError" not in str(audit.metadata)
    assert audit.metadata["query_hash"] == result.query_hash
    assert audit.metadata["mcp_calls"] == 2
    assert len(audit.metadata["log_response_hash"]) == 64


async def test_investigation_falls_back_to_a_safe_default_query() -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    service, client = build_service(store, make_settings())

    await service.investigate(execution_id)

    assert all(call[2]["query"] == "TimeoutError" for call in client.calls)
    assert InvestigationService._search_query("   ") == "error"


async def test_investigation_bounds_and_normalizes_the_query() -> None:
    query = InvestigationService._search_query("  A\n\t" + "x" * 500)

    assert len(query) == 128
    assert "\n" not in query
    assert query.startswith("A x")


async def test_tool_failure_propagates_so_the_worker_can_escalate() -> None:
    store = InMemoryWorkflowStore()
    execution_id = await seed_execution(store)
    client = FakeMcpClient(responses=[ToolTransientError("down")])
    service, _ = build_service(store, make_settings(), client)

    with pytest.raises(ToolUnavailableError):
        await service.investigate(execution_id)

    assert store.executions[execution_id].mcp_call_count == 1
    assert not any(draft.action == "investigation.completed" for draft in store.audits)
