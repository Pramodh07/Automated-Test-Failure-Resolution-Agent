"""secure ingestion and durable queue

Revision ID: 0002_ingestion_and_queue
Revises: 0001_initial
Create Date: 2026-12-05 00:10:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_ingestion_and_queue"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _enum(name: str, *values: str, length: int = 32) -> sa.Enum:
    return sa.Enum(
        *values,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=length,
        validate_strings=True,
    )


JOB_STAGE_VALUES = ("validate_event", "collect_evidence")
JOB_STATUS_VALUES = ("pending", "in_progress", "completed", "dead_letter")


def upgrade() -> None:
    op.add_column("executions", sa.Column("pr_reference", sa.String(length=512), nullable=True))

    op.create_table(
        "queue_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column("stage", _enum("job_stage", *JOB_STAGE_VALUES), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "status",
            _enum("job_status", *JOB_STATUS_VALUES),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("max_attempts", sa.Integer(), server_default=sa.text("5"), nullable=False),
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=1024), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_queue_jobs"),
        sa.ForeignKeyConstraint(
            ["execution_id"],
            ["executions.id"],
            name="fk_queue_jobs_execution_id_executions",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_queue_jobs_idempotency_key"),
        sa.CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        sa.CheckConstraint("max_attempts >= 1", name="max_attempts_positive"),
    )
    op.create_index("ix_queue_jobs_execution_id", "queue_jobs", ["execution_id"])
    op.create_index(
        "ix_queue_jobs_status_available_at", "queue_jobs", ["status", "available_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_queue_jobs_status_available_at", table_name="queue_jobs")
    op.drop_index("ix_queue_jobs_execution_id", table_name="queue_jobs")
    op.drop_table("queue_jobs")
    op.drop_column("executions", "pr_reference")
