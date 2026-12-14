"""Deterministic, bounded investigation use case.

Investigation is deliberately narrow in this phase. It runs two reviewed,
read-only MCP tools using a query derived from the first failed test's error
type, then records a non-sensitive audit summary. It never executes repository
code, never lets the model choose a tool, and treats every tool result as
untrusted data.

A tool failure propagates as :class:`~test_resolution.domain.errors.ToolError`;
the worker converts that into an audited human-review escalation instead of a
workflow failure.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

import structlog

from test_resolution.application.tools import ToolCallOutcome, ToolInvocationService
from test_resolution.config.settings import Settings
from test_resolution.domain.audit import AuditEventDraft
from test_resolution.domain.enums import ActorType
from test_resolution.domain.errors import ExecutionNotFoundError, FailureEventMissingError
from test_resolution.domain.tools import (
    LOCAL_SERVER,
    TOOL_LOG_SEARCH,
    TOOL_RUNBOOK_SEARCH,
)
from test_resolution.ports.repository import WorkflowStore

logger = structlog.get_logger(__name__)

_MAX_QUERY_CHARS = 128
_DEFAULT_LOG_LIMIT = 20
_DEFAULT_RUNBOOK_LIMIT = 5


@dataclass(frozen=True, slots=True)
class InvestigationResult:
    """Outcome of one bounded investigation run."""

    execution_id: UUID
    query_hash: str
    log: ToolCallOutcome
    runbook: ToolCallOutcome


class InvestigationService:
    """Run the approved read-only tools for one classified failure."""

    def __init__(
        self,
        *,
        store: WorkflowStore,
        tools: ToolInvocationService,
        settings: Settings,
        actor_id: str = "investigator",
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._tools = tools
        self._settings = settings
        self._actor_id = actor_id
        self._clock = clock or (lambda: datetime.now(UTC))

    async def investigate(self, execution_id: UUID) -> InvestigationResult:
        execution = await self._store.get_execution(execution_id)
        if execution is None:
            raise ExecutionNotFoundError
        event = await self._store.get_failure_event(execution_id)
        if event is None:
            raise FailureEventMissingError

        query = self._search_query(event.failed_tests[0].error_type if event.failed_tests else "")
        log_limit = min(_DEFAULT_LOG_LIMIT, self._settings.mcp_max_records)
        runbook_limit = min(_DEFAULT_RUNBOOK_LIMIT, self._settings.mcp_max_records)

        # Tool failures intentionally propagate: the worker owns escalation.
        log = await self._tools.invoke(
            execution_id=execution_id,
            server=LOCAL_SERVER,
            tool=TOOL_LOG_SEARCH,
            arguments={"query": query, "limit": log_limit},
            caller_id=self._actor_id,
        )
        runbook = await self._tools.invoke(
            execution_id=execution_id,
            server=LOCAL_SERVER,
            tool=TOOL_RUNBOOK_SEARCH,
            arguments={"query": query, "limit": runbook_limit},
            caller_id=self._actor_id,
        )

        query_hash = hashlib.sha256(query.encode("utf-8")).hexdigest()
        await self._store.append_audit(
            AuditEventDraft(
                execution_id=execution_id,
                actor_type=ActorType.SERVICE,
                actor_id=self._actor_id,
                action="investigation.completed",
                decision="tool_evidence_collected",
                metadata={
                    "query_hash": query_hash,
                    "log_records": len(log.output.records),
                    "log_truncated": log.output.truncated,
                    "log_response_hash": log.invocation.response_hash,
                    "runbook_records": len(runbook.output.records),
                    "runbook_truncated": runbook.output.truncated,
                    "runbook_response_hash": runbook.invocation.response_hash,
                    "mcp_calls": 2,
                },
                occurred_at=self._clock(),
            )
        )
        logger.info(
            "investigation_completed",
            execution_id=str(execution_id),
            query_hash=query_hash,
            log_records=len(log.output.records),
            runbook_records=len(runbook.output.records),
        )
        return InvestigationResult(
            execution_id=execution_id,
            query_hash=query_hash,
            log=log,
            runbook=runbook,
        )

    @staticmethod
    def _search_query(error_type: str) -> str:
        """Derive a literal search term from an untrusted error type.

        The value is only ever used as a case-insensitive literal inside the
        approved adapter, so no quoting or pattern escaping is required. It is
        still bounded and stripped so it always satisfies the tool schema.
        """

        cleaned = " ".join(error_type.split())
        return cleaned[:_MAX_QUERY_CHARS] or "error"
