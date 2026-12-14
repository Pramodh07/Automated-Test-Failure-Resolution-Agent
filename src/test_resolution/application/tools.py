"""Bounded, auditable MCP tool invocation use case.

The model may request a tool, but it cannot authorize one. This service owns the
security envelope around every call:

1. MCP must be enabled and the server must be on the allowlist.
2. The tool must be in the server-side registry.
3. Arguments must match a frozen, ``extra="forbid"`` Pydantic schema.
4. The per-execution call budget is reserved atomically.
5. The call is bounded by a timeout and a small retry budget.
6. Output must match the result schema, is redacted, and is truncated to the
   configured size and record limits.
7. Every authorized or denied call is persisted and audited with non-sensitive
   metadata only.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import structlog
from pydantic import ValidationError

from test_resolution.config.settings import Settings
from test_resolution.domain.audit import AuditEventDraft
from test_resolution.domain.enums import (
    ActorType,
    AuthorizationDecision,
    ToolInvocationStatus,
)
from test_resolution.domain.errors import (
    McpDisabledError,
    ToolArgumentError,
    ToolBudgetExceededError,
    ToolError,
    ToolNotRegisteredError,
    ToolOutputError,
    ToolPermanentError,
    ToolServerNotAllowedError,
    ToolTransientError,
    ToolUnavailableError,
)
from test_resolution.domain.redaction import Redactor
from test_resolution.domain.tools import (
    ToolDefinition,
    ToolOutput,
    ToolRecord,
    ToolRegistry,
)
from test_resolution.observability import get_metrics, span
from test_resolution.ports.mcp import McpClient, ToolInvocationRecord, ToolInvocationStore
from test_resolution.ports.repository import WorkflowStore

logger = structlog.get_logger(__name__)

_MAX_MODEL_RECORDS = 100
_MAX_SUMMARY_CHARS = 2_000
_MAX_SNIPPET_CHARS = 4_000
_MAX_SOURCE_CHARS = 512


@dataclass(frozen=True, slots=True)
class ToolCallOutcome:
    """Validated, redacted, bounded tool output plus its audit record."""

    definition: ToolDefinition
    output: ToolOutput
    invocation: ToolInvocationRecord


class ToolInvocationService:
    """Authorize, validate, bound and audit one MCP tool call."""

    def __init__(
        self,
        *,
        registry: ToolRegistry,
        client: McpClient,
        store: ToolInvocationStore,
        audit_store: WorkflowStore,
        settings: Settings,
        actor_id: str = "tool-invoker",
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._registry = registry
        self._client = client
        self._store = store
        self._audit_store = audit_store
        self._settings = settings
        self._actor_id = actor_id
        self._clock = clock or (lambda: datetime.now(UTC))
        self._sleep = sleep
        # Tool output is untrusted: always redact before persistence or reuse.
        self._redactor = Redactor(enabled=True)

    async def invoke(
        self,
        *,
        execution_id: UUID,
        server: str,
        tool: str,
        arguments: Mapping[str, Any],
        caller_id: str | None = None,
    ) -> ToolCallOutcome:
        actor_id = caller_id or self._actor_id
        if not self._settings.mcp_enabled:
            msg = "MCP tools are disabled by configuration"
            raise McpDisabledError(msg)

        try:
            self._registry.ensure_server_allowed(
                server,
                self._settings.mcp_allowed_server_names,
            )
            definition = self._registry.resolve(server, tool)
        except (ToolServerNotAllowedError, ToolNotRegisteredError) as exc:
            await self._record(
                execution_id=execution_id,
                server=server,
                tool=tool,
                actor_id=actor_id,
                arguments_hash=_hash_arguments(arguments),
                decision=AuthorizationDecision.DENY,
                status=ToolInvocationStatus.DENIED,
                duration_ms=0,
                error_code=exc.code,
            )
            raise

        try:
            validated = definition.arguments_model.model_validate(arguments)
        except ValidationError as exc:
            await self._record(
                execution_id=execution_id,
                server=server,
                tool=tool,
                actor_id=actor_id,
                arguments_hash=_hash_arguments(arguments),
                decision=AuthorizationDecision.DENY,
                status=ToolInvocationStatus.DENIED,
                duration_ms=0,
                error_code=ToolArgumentError.code,
            )
            msg = "tool arguments failed strict schema validation"
            raise ToolArgumentError(msg) from exc

        validated_arguments = validated.model_dump(mode="json")
        arguments_hash = _hash_arguments(validated_arguments)
        started = time.monotonic()

        reserved = await self._store.reserve_mcp_call(
            execution_id,
            max_calls=self._settings.max_mcp_calls_per_execution,
        )
        if not reserved:
            await self._record(
                execution_id=execution_id,
                server=server,
                tool=tool,
                actor_id=actor_id,
                arguments_hash=arguments_hash,
                decision=AuthorizationDecision.ALLOW,
                status=ToolInvocationStatus.DENIED,
                duration_ms=0,
                error_code=ToolBudgetExceededError.code,
            )
            msg = "per-execution MCP call budget is exhausted"
            raise ToolBudgetExceededError(msg)

        attempts = self._settings.mcp_retry_attempts + 1
        last_error: ToolError | None = None
        status = ToolInvocationStatus.ERROR
        error_code = ToolError.code

        for attempt in range(1, attempts + 1):
            try:
                async with span(
                    "mcp.call_tool",
                    attributes={
                        "mcp.server": server,
                        "mcp.tool": tool,
                        "mcp.attempt": attempt,
                    },
                ):
                    raw = await asyncio.wait_for(
                        self._client.call_tool(
                            execution_id=execution_id,
                            server=server,
                            tool=tool,
                            arguments=validated_arguments,
                        ),
                        timeout=definition.timeout_seconds,
                    )
            except TimeoutError:
                last_error = ToolUnavailableError("the tool timed out")
                status = ToolInvocationStatus.TIMEOUT
                error_code = "tool_timeout"
            except ToolPermanentError as exc:
                last_error = ToolUnavailableError("the tool rejected the request")
                status = ToolInvocationStatus.ERROR
                error_code = exc.code
                break
            except ToolTransientError as exc:
                last_error = ToolUnavailableError("the tool was temporarily unavailable")
                status = ToolInvocationStatus.ERROR
                error_code = exc.code
            except Exception:
                # Adapter bugs and unclassified transport errors are bounded and
                # retried, never allowed to crash the workflow.
                last_error = ToolUnavailableError("the tool failed")
                status = ToolInvocationStatus.ERROR
                error_code = "tool_error"
            else:
                try:
                    output = ToolOutput.model_validate(raw.payload)
                except ValidationError:
                    last_error = ToolOutputError("the tool returned invalid output")
                    status = ToolInvocationStatus.ERROR
                    error_code = ToolOutputError.code
                else:
                    sanitized, output_bytes = self._sanitize(output)
                    response_hash = hashlib.sha256(
                        sanitized.model_dump_json().encode("utf-8")
                    ).hexdigest()
                    invocation = await self._record(
                        execution_id=execution_id,
                        server=server,
                        tool=tool,
                        actor_id=actor_id,
                        arguments_hash=arguments_hash,
                        decision=AuthorizationDecision.ALLOW,
                        status=ToolInvocationStatus.SUCCESS,
                        duration_ms=_elapsed_ms(started),
                        response_hash=response_hash,
                        output_bytes=output_bytes,
                        truncated=sanitized.truncated,
                    )
                    return ToolCallOutcome(
                        definition=definition,
                        output=sanitized,
                        invocation=invocation,
                    )

            if attempt < attempts:
                await self._sleep(self._settings.mcp_retry_base_seconds * (2 ** (attempt - 1)))

        await self._record(
            execution_id=execution_id,
            server=server,
            tool=tool,
            actor_id=actor_id,
            arguments_hash=arguments_hash,
            decision=AuthorizationDecision.ALLOW,
            status=status,
            duration_ms=_elapsed_ms(started),
            error_code=error_code,
        )
        if last_error is None:  # pragma: no cover - defensive
            msg = "the tool failed without a recorded error"
            raise ToolUnavailableError(msg)
        raise last_error

    async def _record(
        self,
        *,
        execution_id: UUID,
        server: str,
        tool: str,
        actor_id: str,
        arguments_hash: str,
        decision: AuthorizationDecision,
        status: ToolInvocationStatus,
        duration_ms: int,
        error_code: str | None = None,
        response_hash: str | None = None,
        output_bytes: int = 0,
        truncated: bool = False,
    ) -> ToolInvocationRecord:
        record = ToolInvocationRecord(
            execution_id=execution_id,
            server_name=server,
            tool_name=tool,
            actor_id=actor_id,
            arguments_hash=arguments_hash,
            authorization_decision=decision,
            status=status,
            duration_ms=duration_ms,
            error_code=error_code,
            response_hash=response_hash,
            output_bytes=output_bytes,
            truncated=truncated,
        )
        await self._store.record_invocation(record)
        get_metrics().record_mcp_call(
            server=server,
            tool=tool,
            status=status.value,
            duration_seconds=max(duration_ms, 0) / 1000.0,
        )
        if decision is AuthorizationDecision.DENY:
            get_metrics().record_policy_denial(
                decision="tool_denied",
                reason_code=error_code or "not_authorized",
            )
        await self._audit_store.append_audit(
            AuditEventDraft(
                execution_id=execution_id,
                actor_type=ActorType.SERVICE,
                actor_id=actor_id,
                action="tool.invoked",
                decision="allow" if decision is AuthorizationDecision.ALLOW else "deny",
                metadata={
                    "server": server,
                    "tool": tool,
                    "decision": decision.value,
                    "status": status.value,
                    "duration_ms": duration_ms,
                    "arguments_hash": arguments_hash,
                    "error_code": error_code,
                    "response_hash": response_hash,
                    "output_bytes": output_bytes,
                    "truncated": truncated,
                },
                occurred_at=self._clock(),
            )
        )
        logger.info(
            "tool_invoked",
            execution_id=str(execution_id),
            actor_id=actor_id,
            server=server,
            tool=tool,
            decision=decision.value,
            status=status.value,
            duration_ms=duration_ms,
            error_code=error_code,
        )
        return record

    def _sanitize(self, output: ToolOutput) -> tuple[ToolOutput, int]:
        redact = self._redactor.redact_text
        summary = redact(output.summary).text[:_MAX_SUMMARY_CHARS] or "Tool output"
        limit = min(self._settings.mcp_max_records, _MAX_MODEL_RECORDS)
        records = [
            ToolRecord(
                source=redact(record.source).text[:_MAX_SOURCE_CHARS] or "tool",
                line=record.line,
                snippet=redact(record.snippet).text[:_MAX_SNIPPET_CHARS] or "[redacted]",
            )
            for record in output.records[:limit]
        ]
        truncated = output.truncated or len(output.records) > len(records)
        sanitized = ToolOutput(summary=summary, records=records, truncated=truncated)

        def size(value: ToolOutput) -> int:
            return len(value.model_dump_json().encode("utf-8"))

        while size(sanitized) > self._settings.mcp_max_response_bytes and sanitized.records:
            sanitized = sanitized.model_copy(
                update={"records": sanitized.records[:-1], "truncated": True}
            )
        if size(sanitized) > self._settings.mcp_max_response_bytes:
            overflow = size(sanitized) - self._settings.mcp_max_response_bytes
            keep = max(len(sanitized.summary) - overflow - 1, 1)
            sanitized = sanitized.model_copy(
                update={"summary": sanitized.summary[:keep], "truncated": True}
            )
        return sanitized, size(sanitized)


def _hash_arguments(arguments: Mapping[str, Any]) -> str:
    try:
        payload = json.dumps(
            arguments,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError):
        payload = repr(sorted((str(key), repr(value)) for key, value in arguments.items()))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _elapsed_ms(started: float) -> int:
    return max(int((time.monotonic() - started) * 1000), 0)
