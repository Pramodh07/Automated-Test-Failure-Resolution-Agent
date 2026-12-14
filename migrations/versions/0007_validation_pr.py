"""deterministic validation runs and pull request ledger

Revision ID: 0007_validation_pr
Revises: 0006_patch_sandbox
Create Date: 2026-12-09 12:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007_validation_pr"
down_revision: str | None = "0006_patch_sandbox"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

VALIDATION_GATE_VALUES = (
    "static_analysis",
    "type_check",
    "unit_tests",
    "previously_failing_test",
    "regression",
    "security",
    "patch_application",
    "policy",
    "secret_scan",
)

PULL_REQUEST_STATUS_VALUES = ("open", "closed")


def _enum(name: str, *values: str, length: int = 32) -> sa.Enum:
    return sa.Enum(
        *values,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=length,
        validate_strings=True,
    )


def upgrade() -> None:
    op.add_column(
        "validation_runs",
        sa.Column(
            "gate",
            sa.String(length=32),
            nullable=False,
            server_default="unit_tests",
        ),
    )
    op.create_check_constraint(
        "gate",
        "validation_runs",
        "gate IN ("
        + ", ".join(f"'{value}'" for value in VALIDATION_GATE_VALUES)
        + ")",
    )
    op.add_column(
        "validation_runs",
        sa.Column(
            "mandatory",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "validation_runs",
        sa.Column(
            "attempt",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )
    op.add_column(
        "validation_runs",
        sa.Column("exit_code", sa.Integer(), nullable=True),
    )
    op.add_column(
        "validation_runs",
        sa.Column(
            "duration_ms",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "validation_runs",
        sa.Column(
            "output_bytes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "validation_runs",
        sa.Column(
            "truncated",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.create_check_constraint(
        "attempt_positive",
        "validation_runs",
        "attempt >= 1",
    )
    op.create_check_constraint(
        "duration_non_negative",
        "validation_runs",
        "duration_ms >= 0",
    )
    op.create_check_constraint(
        "output_bytes_non_negative",
        "validation_runs",
        "output_bytes >= 0",
    )
    op.create_unique_constraint(
        "uq_validation_runs_patch_suite_attempt",
        "validation_runs",
        ["patch_id", "suite_name", "attempt"],
    )
    op.create_index(
        "ix_validation_runs_patch_attempt",
        "validation_runs",
        ["patch_id", "attempt"],
    )

    op.create_table(
        "pull_requests",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column("patch_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("repository", sa.String(length=255), nullable=False),
        sa.Column("base_branch", sa.String(length=255), nullable=False),
        sa.Column("head_branch", sa.String(length=255), nullable=False),
        sa.Column("external_id", sa.String(length=255), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("url", sa.String(length=1024), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("body_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            _enum("pull_request_status", *PULL_REQUEST_STATUS_VALUES),
            server_default="open",
            nullable=False,
        ),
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
        sa.ForeignKeyConstraint(
            ["execution_id"],
            ["executions.id"],
            name="fk_pull_requests_execution_id_executions",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["patch_id"],
            ["patches.id"],
            name="fk_pull_requests_patch_id_patches",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_pull_requests"),
    )
    op.create_check_constraint(
        "number_positive",
        "pull_requests",
        "number >= 1",
    )
    op.create_unique_constraint(
        "uq_pull_requests_provider_repository_head_branch",
        "pull_requests",
        ["provider", "repository", "head_branch"],
    )
    op.create_index(
        "ix_pull_requests_execution_id",
        "pull_requests",
        ["execution_id"],
    )
    op.create_index(
        "ix_pull_requests_patch_id",
        "pull_requests",
        ["patch_id"],
    )
    op.create_index(
        "ix_pull_requests_head_branch",
        "pull_requests",
        ["head_branch"],
    )
    op.create_index(
        "ix_pull_requests_execution_created_at",
        "pull_requests",
        ["execution_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_pull_requests_execution_created_at", table_name="pull_requests")
    op.drop_index("ix_pull_requests_head_branch", table_name="pull_requests")
    op.drop_index("ix_pull_requests_patch_id", table_name="pull_requests")
    op.drop_index("ix_pull_requests_execution_id", table_name="pull_requests")
    op.drop_constraint(
        "uq_pull_requests_provider_repository_head_branch",
        "pull_requests",
        type_="unique",
    )
    op.drop_constraint("number_positive", "pull_requests", type_="check")
    op.drop_table("pull_requests")

    op.drop_index("ix_validation_runs_patch_attempt", table_name="validation_runs")
    op.drop_constraint(
        "uq_validation_runs_patch_suite_attempt",
        "validation_runs",
        type_="unique",
    )
    op.drop_constraint("output_bytes_non_negative", "validation_runs", type_="check")
    op.drop_constraint("duration_non_negative", "validation_runs", type_="check")
    op.drop_constraint("attempt_positive", "validation_runs", type_="check")
    op.drop_column("validation_runs", "truncated")
    op.drop_column("validation_runs", "output_bytes")
    op.drop_column("validation_runs", "duration_ms")
    op.drop_column("validation_runs", "exit_code")
    op.drop_column("validation_runs", "attempt")
    op.drop_column("validation_runs", "mandatory")
    op.drop_constraint("gate", "validation_runs", type_="check")
    op.drop_column("validation_runs", "gate")
