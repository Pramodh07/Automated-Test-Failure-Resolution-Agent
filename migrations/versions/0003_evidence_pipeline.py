"""evidence provenance, signatures and retention

Revision ID: 0003_evidence_pipeline
Revises: 0002_ingestion_and_queue
Create Date: 2026-12-06 09:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_evidence_pipeline"
down_revision: str | None = "0002_ingestion_and_queue"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("executions", sa.Column("failure_signature", sa.String(length=64), nullable=True))
    op.create_index(
        "ix_executions_failure_signature",
        "executions",
        ["failure_signature"],
    )

    op.add_column(
        "evidence",
        sa.Column("source_reference", sa.String(length=256), nullable=True),
    )
    op.add_column("evidence", sa.Column("mime_type", sa.String(length=128), nullable=True))
    op.add_column("evidence", sa.Column("size_bytes", sa.Integer(), nullable=True))

    # Existing rows predate provenance columns; backfill conservatively.
    op.execute(
        "UPDATE evidence SET source_reference = '', "
        "mime_type = 'application/octet-stream', size_bytes = 0 "
        "WHERE source_reference IS NULL OR mime_type IS NULL OR size_bytes IS NULL"
    )
    op.alter_column("evidence", "source_reference", existing_type=sa.String(length=256), nullable=False)
    op.alter_column("evidence", "mime_type", existing_type=sa.String(length=128), nullable=False)
    op.alter_column("evidence", "size_bytes", existing_type=sa.Integer(), nullable=False)

    op.create_unique_constraint(
        "uq_evidence_execution_kind_content_hash",
        "evidence",
        ["execution_id", "kind", "content_hash"],
    )
    op.create_check_constraint(
        "ck_evidence_size_bytes_non_negative",
        "evidence",
        "size_bytes >= 0",
    )
    op.create_index(
        "ix_evidence_execution_created_at",
        "evidence",
        ["execution_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_evidence_execution_created_at", table_name="evidence")
    op.drop_constraint("ck_evidence_size_bytes_non_negative", "evidence", type_="check")
    op.drop_constraint(
        "uq_evidence_execution_kind_content_hash",
        "evidence",
        type_="unique",
    )
    op.drop_column("evidence", "size_bytes")
    op.drop_column("evidence", "mime_type")
    op.drop_column("evidence", "source_reference")
    op.drop_index("ix_executions_failure_signature", table_name="executions")
    op.drop_column("executions", "failure_signature")
