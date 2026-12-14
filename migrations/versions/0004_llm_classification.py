"""LLM classification stage and per-execution budgets

Revision ID: 0004_llm_classification
Revises: 0003_evidence_pipeline
Create Date: 2026-12-07 09:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_llm_classification"
down_revision: str | None = "0003_evidence_pipeline"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "executions",
        sa.Column(
            "llm_call_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "executions",
        sa.Column(
            "llm_cost_usd",
            sa.Float(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_check_constraint(
        "llm_call_count_non_negative",
        "executions",
        "llm_call_count >= 0",
    )
    op.create_check_constraint(
        "llm_cost_non_negative",
        "executions",
        "llm_cost_usd >= 0",
    )

    op.drop_constraint("job_stage", "queue_jobs", type_="check")
    op.create_check_constraint(
        "job_stage",
        "queue_jobs",
        "stage IN ('validate_event', 'collect_evidence', 'classify_failure')",
    )


def downgrade() -> None:
    op.drop_constraint("job_stage", "queue_jobs", type_="check")
    op.create_check_constraint(
        "job_stage",
        "queue_jobs",
        "stage IN ('validate_event', 'collect_evidence')",
    )

    op.drop_constraint(
        "llm_cost_non_negative",
        "executions",
        type_="check",
    )
    op.drop_constraint(
        "llm_call_count_non_negative",
        "executions",
        type_="check",
    )
    op.drop_column("executions", "llm_cost_usd")
    op.drop_column("executions", "llm_call_count")
