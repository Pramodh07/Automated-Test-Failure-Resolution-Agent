"""PostgreSQL tool-invocation audit and per-execution MCP budget adapter.

The call budget is reserved with a single conditional ``UPDATE ... RETURNING``,
so concurrent workers cannot overrun ``max_mcp_calls_per_execution``. Invocation
rows contain only non-sensitive metadata: arguments and output are represented
by hashes and byte counts, never by their content.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import update

from test_resolution.adapters.database.engine import Database
from test_resolution.adapters.database.models import Execution, ToolInvocation
from test_resolution.ports.mcp import ToolInvocationRecord


class SqlAlchemyToolInvocationStore:
    """Durable tool-invocation store backed by PostgreSQL."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def reserve_mcp_call(self, execution_id: UUID, *, max_calls: int) -> bool:
        if max_calls < 0:
            msg = "MCP call budgets must not be negative"
            raise ValueError(msg)
        statement = (
            update(Execution)
            .where(
                Execution.id == execution_id,
                Execution.mcp_call_count < max_calls,
            )
            .values(
                mcp_call_count=Execution.mcp_call_count + 1,
                updated_at=datetime.now(UTC),
            )
            .returning(Execution.id)
        )
        async with self._database.session() as session:
            return await session.scalar(statement) is not None

    async def record_invocation(self, record: ToolInvocationRecord) -> None:
        async with self._database.session() as session:
            session.add(
                ToolInvocation(
                    id=uuid.uuid4(),
                    execution_id=record.execution_id,
                    server_name=record.server_name,
                    tool_name=record.tool_name,
                    actor_id=record.actor_id,
                    arguments_hash=record.arguments_hash,
                    authorization_decision=record.authorization_decision,
                    status=record.status,
                    duration_ms=record.duration_ms,
                    error_code=record.error_code,
                    response_hash=record.response_hash,
                    output_bytes=record.output_bytes,
                    truncated=record.truncated,
                    created_at=datetime.now(UTC),
                )
            )
            await session.flush()
