"""MCP tool registry, budgets and invocation audit

Revision ID: 0005_mcp_tools
Revises: 0004_llm_classification
Create Date: 2026-12-08 09:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_mcp_tools"
down_revision: str | None = "0004_llm_classification"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "executions",
        sa.Column(
            "mcp_call_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_check_constraint(
        "mcp_call_count_non_negative",
        "executions",
        "mcp_call_count >= 0",
    )

    op.add_column(
        "tool_invocations",
        sa.Column(
            "actor_id",
            sa.String(length=128),
            nullable=False,
            server_default=sa.text("'tool-invoker'"),
        ),
    )
    op.add_column(
        "tool_invocations",
        sa.Column("response_hash", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "tool_invocations",
        sa.Column(
            "output_bytes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "tool_invocations",
        sa.Column(
            "truncated",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.create_check_constraint(
        "output_bytes_non_negative",
        "tool_invocations",
        "output_bytes >= 0",
    )

    op.drop_constraint("job_stage", "queue_jobs", type_="check")
    op.create_check_constraint(
        "job_stage",
        "queue_jobs",
        "stage IN ('validate_event', 'collect_evidence', 'classify_failure', 'investigate')",
    )


def downgrade() -> None:
    op.drop_constraint("job_stage", "queue_jobs", type_="check")
    op.create_check_constraint(
        "job_stage",
        "queue_jobs",
        "stage IN ('validate_event', 'collect_evidence', 'classify_failure')",
    )

    op.drop_constraint(
        "output_bytes_non_negative",
        "tool_invocations",
        type_="check",
    )
    op.drop_column("tool_invocations", "truncated")
    op.drop_column("tool_invocations", "output_bytes")
    op.drop_column("tool_invocations", "response_hash")
    op.drop_column("tool_invocations", "actor_id")

    op.drop_constraint(
        "mcp_call_count_non_negative",
        "executions",
        type_="check",
    )
    op.drop_column("executions", "mcp_call_count")
