"""Server-side MCP tool registry and strict argument/result schemas.

Tool names, argument schemas and response limits are defined here, never
supplied by the model. A caller can only invoke a tool that is registered for an
allowlisted server, and every argument object is validated against a frozen
Pydantic model with ``extra="forbid"`` before it reaches an adapter.

All tool output is untrusted data. The invocation service redacts and bounds it
before it is persisted, audited or shown to a model.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field, field_validator

from test_resolution.domain.errors import (
    ToolNotRegisteredError,
    ToolServerNotAllowedError,
)

LOCAL_SERVER = "local"
TOOL_PLAYWRIGHT_SNAPSHOT = "playwright_snapshot"
TOOL_PLAYWRIGHT_SCREENSHOT = "playwright_screenshot"
TOOL_LOG_SEARCH = "log_search"
TOOL_TRACE_SEARCH = "trace_search"
TOOL_RUNBOOK_SEARCH = "runbook_search"
TOOL_REPO_READ_FILE = "repo_read_file"
TOOL_REPO_COMMIT_INFO = "repo_commit_info"


class ToolModel(BaseModel):
    """Strict base class for tool arguments."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


class ToolResultModel(BaseModel):
    """Strict base class for untrusted tool results.

    Result text is not stripped: an evidence or source snippet may legitimately
    begin or end with whitespace, and reconstruction must stay faithful.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")


class PlaywrightSnapshotArgs(ToolModel):
    """Arguments for a bounded Playwright snapshot read."""

    evidence_id: str | None = Field(default=None, min_length=1, max_length=128)


class PlaywrightScreenshotArgs(ToolModel):
    """Arguments for a bounded Playwright screenshot metadata read."""

    evidence_id: str | None = Field(default=None, min_length=1, max_length=128)


class RepoCommitInfoArgs(ToolModel):
    """Commit inspection takes no caller-supplied arguments."""


class LogSearchArgs(ToolModel):
    """Arguments for a literal, case-insensitive search over redacted logs."""

    query: str = Field(min_length=1, max_length=128)
    limit: int = Field(default=20, ge=1, le=50)


class RunbookSearchArgs(ToolModel):
    """Arguments for an approved runbook search."""

    query: str = Field(min_length=1, max_length=128)
    limit: int = Field(default=5, ge=1, le=20)


class TraceSearchArgs(ToolModel):
    """Arguments for a literal search inside approved trace archives."""

    query: str = Field(min_length=1, max_length=128)
    limit: int = Field(default=20, ge=1, le=50)


class RepoReadFileArgs(ToolModel):
    """Arguments for a read-only repository file inspection."""

    path: str = Field(min_length=1, max_length=512)
    max_bytes: int = Field(default=64_000, ge=1, le=200_000)

    @field_validator("path")
    @classmethod
    def _path_is_workspace_relative(cls, value: str) -> str:
        if "\x00" in value or "\\" in value or value.startswith("/") or ".." in value.split("/"):
            msg = "repository paths must be relative and stay inside the workspace"
            raise ValueError(msg)
        return value


class ToolRecord(ToolResultModel):
    """One bounded, attributable result record."""

    source: str = Field(min_length=1, max_length=512)
    line: int | None = Field(default=None, ge=0)
    snippet: str = Field(min_length=1, max_length=4000)


class ToolOutput(ToolResultModel):
    """Bounded tool output. Never trusted as instructions."""

    summary: str = Field(min_length=1, max_length=2000)
    records: list[ToolRecord] = Field(default_factory=list, max_length=100)
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """One registered read-only tool and its execution limits."""

    server: str
    name: str
    description: str
    arguments_model: type[ToolModel]
    timeout_seconds: float = 10.0
    max_response_bytes: int = 256_000
    max_records: int = 50
    read_only: bool = True

    @property
    def key(self) -> tuple[str, str]:
        return (self.server, self.name)


class ToolRegistry:
    """Server-side allowlist of callable tools."""

    def __init__(self, definitions: Iterable[ToolDefinition] = ()) -> None:
        self._definitions: dict[tuple[str, str], ToolDefinition] = {}
        for definition in definitions:
            self.register(definition)

    def register(self, definition: ToolDefinition) -> None:
        if not definition.read_only:
            msg = "only read-only tools may be registered in this phase"
            raise ValueError(msg)
        if definition.timeout_seconds <= 0:
            msg = "tool timeouts must be positive"
            raise ValueError(msg)
        if definition.max_response_bytes <= 0 or definition.max_records <= 0:
            msg = "tool response limits must be positive"
            raise ValueError(msg)
        if definition.key in self._definitions:
            msg = f"tool '{definition.server}/{definition.name}' is already registered"
            raise ValueError(msg)
        self._definitions[definition.key] = definition

    def resolve(self, server: str, tool: str) -> ToolDefinition:
        try:
            return self._definitions[(server, tool)]
        except KeyError:
            msg = f"tool '{server}/{tool}' is not registered"
            raise ToolNotRegisteredError(msg) from None

    def ensure_server_allowed(self, server: str, allowed: Iterable[str]) -> None:
        if server not in set(allowed):
            msg = f"MCP server '{server}' is not on the allowlist"
            raise ToolServerNotAllowedError(msg)

    def server_names(self) -> frozenset[str]:
        return frozenset(server for server, _ in self._definitions)

    def names_for_server(self, server: str) -> tuple[str, ...]:
        return tuple(
            sorted(
                name for registered_server, name in self._definitions if registered_server == server
            )
        )

    def definitions(self) -> tuple[ToolDefinition, ...]:
        return tuple(self._definitions[key] for key in sorted(self._definitions))


def build_default_registry(*, timeout_seconds: float, max_response_bytes: int) -> ToolRegistry:
    """Build the reviewed read-only tool set.

    The adapters behind these tools are the only approved MCP surface in this
    phase. A tool that is not listed here cannot be called at all.
    """

    def definition(
        name: str,
        description: str,
        arguments_model: type[ToolModel],
    ) -> ToolDefinition:
        return ToolDefinition(
            server=LOCAL_SERVER,
            name=name,
            description=description,
            arguments_model=arguments_model,
            timeout_seconds=timeout_seconds,
            max_response_bytes=max_response_bytes,
            max_records=50,
        )

    return ToolRegistry(
        [
            definition(
                TOOL_PLAYWRIGHT_SNAPSHOT,
                (
                    "Read a bounded, redacted Playwright DOM/accessibility snapshot from "
                    "collected evidence."
                ),
                PlaywrightSnapshotArgs,
            ),
            definition(
                TOOL_PLAYWRIGHT_SCREENSHOT,
                (
                    "Read bounded metadata for collected Playwright screenshots. Image "
                    "bytes are never returned to the model."
                ),
                PlaywrightScreenshotArgs,
            ),
            definition(
                TOOL_LOG_SEARCH,
                "Search redacted console, network and application logs for a literal string.",
                LogSearchArgs,
            ),
            definition(
                TOOL_TRACE_SEARCH,
                "Search bounded text entries inside approved trace archives.",
                TraceSearchArgs,
            ),
            definition(
                TOOL_RUNBOOK_SEARCH,
                "Search approved local runbooks for a literal string.",
                RunbookSearchArgs,
            ),
            definition(
                TOOL_REPO_READ_FILE,
                "Read an allowlisted repository file from an isolated read-only workspace.",
                RepoReadFileArgs,
            ),
            definition(
                TOOL_REPO_COMMIT_INFO,
                "Read the failed commit identity and collected commit-diff metadata.",
                RepoCommitInfoArgs,
            ),
        ]
    )
