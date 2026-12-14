"""Unit tests for the server-side MCP tool registry."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from test_resolution.domain.errors import ToolNotRegisteredError, ToolServerNotAllowedError
from test_resolution.domain.tools import (
    LOCAL_SERVER,
    TOOL_LOG_SEARCH,
    TOOL_PLAYWRIGHT_SCREENSHOT,
    TOOL_PLAYWRIGHT_SNAPSHOT,
    TOOL_REPO_COMMIT_INFO,
    TOOL_REPO_READ_FILE,
    TOOL_RUNBOOK_SEARCH,
    TOOL_TRACE_SEARCH,
    LogSearchArgs,
    PlaywrightScreenshotArgs,
    PlaywrightSnapshotArgs,
    RepoCommitInfoArgs,
    RepoReadFileArgs,
    RunbookSearchArgs,
    ToolDefinition,
    ToolRegistry,
    TraceSearchArgs,
    build_default_registry,
)


def test_default_registry_contains_only_reviewed_read_only_tools() -> None:
    registry = build_default_registry(timeout_seconds=5.0, max_response_bytes=10_000)

    assert registry.server_names() == frozenset({LOCAL_SERVER})
    assert registry.names_for_server(LOCAL_SERVER) == (
        TOOL_LOG_SEARCH,
        TOOL_PLAYWRIGHT_SCREENSHOT,
        TOOL_PLAYWRIGHT_SNAPSHOT,
        TOOL_REPO_COMMIT_INFO,
        TOOL_REPO_READ_FILE,
        TOOL_RUNBOOK_SEARCH,
        TOOL_TRACE_SEARCH,
    )
    assert all(definition.read_only for definition in registry.definitions())
    assert all(definition.timeout_seconds == 5.0 for definition in registry.definitions())
    assert all(definition.max_response_bytes == 10_000 for definition in registry.definitions())


def test_unregistered_tool_cannot_be_resolved() -> None:
    registry = build_default_registry(timeout_seconds=5.0, max_response_bytes=10_000)

    with pytest.raises(ToolNotRegisteredError):
        registry.resolve(LOCAL_SERVER, "shell_exec")
    with pytest.raises(ToolNotRegisteredError):
        registry.resolve("unknown-server", "log_search")


def test_server_allowlist_is_checked_separately_from_registration() -> None:
    registry = build_default_registry(timeout_seconds=5.0, max_response_bytes=10_000)

    registry.ensure_server_allowed(LOCAL_SERVER, ["local"])
    with pytest.raises(ToolServerNotAllowedError):
        registry.ensure_server_allowed(LOCAL_SERVER, ["playwright", "repo"])


def test_duplicate_registration_is_rejected() -> None:
    definition = ToolDefinition(
        server=LOCAL_SERVER,
        name="log_search",
        description="test",
        arguments_model=LogSearchArgs,
    )
    registry = ToolRegistry([definition])

    with pytest.raises(ValueError, match="already registered"):
        registry.register(definition)


def test_registry_rejects_mutating_tools() -> None:
    with pytest.raises(ValueError, match="read-only"):
        ToolRegistry(
            [
                ToolDefinition(
                    server=LOCAL_SERVER,
                    name="write_file",
                    description="test",
                    arguments_model=LogSearchArgs,
                    read_only=False,
                )
            ]
        )


@pytest.mark.parametrize(
    "definition",
    [
        ToolDefinition(
            server=LOCAL_SERVER,
            name="bad-timeout",
            description="test",
            arguments_model=LogSearchArgs,
            timeout_seconds=0,
        ),
        ToolDefinition(
            server=LOCAL_SERVER,
            name="bad-bytes",
            description="test",
            arguments_model=LogSearchArgs,
            max_response_bytes=0,
        ),
        ToolDefinition(
            server=LOCAL_SERVER,
            name="bad-records",
            description="test",
            arguments_model=LogSearchArgs,
            max_records=0,
        ),
    ],
)
def test_registry_rejects_unbounded_definitions(definition: ToolDefinition) -> None:
    with pytest.raises(ValueError, match="positive"):
        ToolRegistry([definition])


def test_argument_models_are_strict_and_bounded() -> None:
    with pytest.raises(ValidationError):
        LogSearchArgs.model_validate({"query": "timeout", "limit": 20, "extra": True})
    with pytest.raises(ValidationError):
        LogSearchArgs.model_validate({"query": "", "limit": 20})
    with pytest.raises(ValidationError):
        LogSearchArgs.model_validate({"query": "timeout", "limit": 0})
    with pytest.raises(ValidationError):
        LogSearchArgs.model_validate({"query": "timeout", "limit": 51})
    with pytest.raises(ValidationError):
        PlaywrightSnapshotArgs.model_validate({"evidence_id": "x" * 129})
    with pytest.raises(ValidationError):
        PlaywrightScreenshotArgs.model_validate({"evidence_id": "x" * 129})
    with pytest.raises(ValidationError):
        RepoCommitInfoArgs.model_validate({"path": "src/app.py"})
    with pytest.raises(ValidationError):
        RunbookSearchArgs.model_validate({"query": "runbook", "limit": 21})
    with pytest.raises(ValidationError):
        TraceSearchArgs.model_validate({"query": "trace", "limit": 51})
    with pytest.raises(ValidationError):
        RepoReadFileArgs.model_validate({"path": "src/app.py", "max_bytes": 200_001})
    with pytest.raises(ValidationError):
        RepoReadFileArgs.model_validate({"path": "/etc/passwd"})


def test_argument_models_accept_valid_values() -> None:
    assert LogSearchArgs.model_validate({"query": "timeout"}).limit == 20
    assert RunbookSearchArgs.model_validate({"query": "flaky"}).limit == 5
    assert TraceSearchArgs.model_validate({"query": "trace"}).limit == 20
    assert RepoReadFileArgs.model_validate({"path": "src/app.py"}).max_bytes == 64_000
