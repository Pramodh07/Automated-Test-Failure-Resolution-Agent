"""patch plans, risk classification and sandbox lifecycle

Revision ID: 0006_patch_sandbox
Revises: 0005_mcp_tools
Create Date: 2026-12-08 12:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006_patch_sandbox"
down_revision: str | None = "0005_mcp_tools"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "patches",
        sa.Column(
            "plan_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.add_column(
        "patches",
        sa.Column(
            "risk_level",
            sa.String(length=32),
            nullable=False,
            server_default="low",
        ),
    )
    op.create_check_constraint(
        "risk_level",
        "patches",
        "risk_level IN ('low', 'medium', 'high', 'critical')",
    )
    op.add_column(
        "patches",
        sa.Column(
            "policy_reasons",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.add_column(
        "patches",
        sa.Column(
            "protected_categories",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.add_column(
        "patches",
        sa.Column(
            "changed_files",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.add_column(
        "patches",
        sa.Column(
            "lines_added",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "patches",
        sa.Column(
            "lines_removed",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_check_constraint(
        "lines_added_non_negative",
        "patches",
        "lines_added >= 0",
    )
    op.create_check_constraint(
        "lines_removed_non_negative",
        "patches",
        "lines_removed >= 0",
    )
    op.add_column(
        "patches",
        sa.Column("sandbox_reference", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "patches",
        sa.Column("base_tree_hash", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "patches",
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "patches",
        sa.Column("cleaned_up_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_patches_diff_hash", "patches", ["diff_hash"])


def downgrade() -> None:
    op.drop_index("ix_patches_diff_hash", table_name="patches")
    op.drop_column("patches", "cleaned_up_at")
    op.drop_column("patches", "applied_at")
    op.drop_column("patches", "base_tree_hash")
    op.drop_column("patches", "sandbox_reference")
    op.drop_constraint("lines_removed_non_negative", "patches", type_="check")
    op.drop_constraint("lines_added_non_negative", "patches", type_="check")
    op.drop_column("patches", "lines_removed")
    op.drop_column("patches", "lines_added")
    op.drop_column("patches", "changed_files")
    op.drop_column("patches", "protected_categories")
    op.drop_column("patches", "policy_reasons")
    op.drop_constraint("risk_level", "patches", type_="check")
    op.drop_column("patches", "risk_level")
    op.drop_column("patches", "plan_json")
