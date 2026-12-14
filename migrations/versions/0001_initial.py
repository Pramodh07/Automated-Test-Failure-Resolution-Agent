"""initial schema

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-05 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial"
down_revision: str | None = None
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


EXECUTION_STATE_VALUES = (
    "received",
    "validating_event",
    "rejected",
    "queued",
    "collecting_evidence",
    "classifying",
    "investigating",
    "patch_planning",
    "policy_check",
    "patching",
    "validating",
    "pr_ready",
    "pr_created",
    "human_review",
    "approved",
    "changes_requested",
    "closed",
    "blocked",
    "needs_human_review",
    "failed",
)

FAILURE_CATEGORY_VALUES = (
    "application_bug",
    "test_defect",
    "flaky_test",
    "test_data",
    "environment",
    "infrastructure",
    "security_related",
    "unknown",
)

EVIDENCE_KIND_VALUES = (
    "playwright_report",
    "trace",
    "screenshot",
    "console_log",
    "network_log",
    "application_log",
    "commit_diff",
    "source_file",
    "test_file",
    "runbook",
    "other",
)

REDACTION_STATUS_VALUES = ("pending", "redacted", "not_required", "failed")

EVIDENCE_CLASSIFICATION_VALUES = ("internal", "confidential", "restricted")

AGENT_STEP_TYPE_VALUES = (
    "evidence_collection",
    "classification",
    "investigation",
    "patch_planning",
    "patching",
    "validation",
    "pr_creation",
)

STEP_STATUS_VALUES = ("pending", "running", "succeeded", "failed", "skipped")

AUTHORIZATION_DECISION_VALUES = ("allow", "deny")

ACTOR_TYPE_VALUES = ("service", "agent", "human", "system")

TOOL_INVOCATION_STATUS_VALUES = ("success", "error", "denied", "timeout")

PATCH_POLICY_STATUS_VALUES = ("pending", "allowed", "denied", "requires_security_review")

VALIDATION_STATUS_VALUES = ("pending", "running", "passed", "failed", "inconclusive", "error")


def upgrade() -> None:
    op.create_table(
        "executions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("repository_id", sa.String(length=255), nullable=False),
        sa.Column("commit_sha", sa.String(length=64), nullable=False),
        sa.Column("branch", sa.String(length=255), nullable=False),
        sa.Column("ci_run_id", sa.String(length=255), nullable=False),
        sa.Column("environment", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            _enum("execution_state", *EXECUTION_STATE_VALUES),
            server_default="received",
            nullable=False,
        ),
        sa.Column(
            "failure_category",
            _enum("failure_category", *FAILURE_CATEGORY_VALUES),
            nullable=True,
        ),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("attempt_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("correlation_id", sa.String(length=128), nullable=False),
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
        sa.CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="confidence_range",
        ),
        sa.CheckConstraint("attempt_count >= 0", name="attempt_count_non_negative"),
        sa.PrimaryKeyConstraint("id", name="pk_executions"),
        sa.UniqueConstraint("event_id", name="uq_executions_event_id"),
    )
    op.create_index("ix_executions_repository_id", "executions", ["repository_id"])
    op.create_index("ix_executions_commit_sha", "executions", ["commit_sha"])
    op.create_index("ix_executions_status", "executions", ["status"])

    op.create_table(
        "failure_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column("schema_version", sa.String(length=16), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("payload_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["execution_id"],
            ["executions.id"],
            name="fk_failure_events_execution_id_executions",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_failure_events"),
        sa.UniqueConstraint("execution_id", name="uq_failure_events_execution_id"),
    )

    op.create_table(
        "evidence",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column(
            "kind",
            _enum("evidence_kind", *EVIDENCE_KIND_VALUES),
            nullable=False,
        ),
        sa.Column("storage_key", sa.String(length=512), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=255), nullable=False),
        sa.Column(
            "redaction_status",
            _enum("redaction_status", *REDACTION_STATUS_VALUES),
            server_default="pending",
            nullable=False,
        ),
        sa.Column(
            "classification",
            _enum("evidence_classification", *EVIDENCE_CLASSIFICATION_VALUES),
            server_default="restricted",
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["execution_id"],
            ["executions.id"],
            name="fk_evidence_execution_id_executions",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_evidence"),
        sa.UniqueConstraint("storage_key", name="uq_evidence_storage_key"),
    )
    op.create_index("ix_evidence_execution_id", "evidence", ["execution_id"])
    op.create_index("ix_evidence_expires_at", "evidence", ["expires_at"])

    op.create_table(
        "agent_steps",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column("step_number", sa.Integer(), nullable=False),
        sa.Column(
            "step_type",
            _enum("agent_step_type", *AGENT_STEP_TYPE_VALUES),
            nullable=False,
        ),
        sa.Column("input_reference", sa.String(length=512), nullable=True),
        sa.Column("output_reference", sa.String(length=512), nullable=True),
        sa.Column(
            "status",
            _enum("step_status", *STEP_STATUS_VALUES),
            server_default="pending",
            nullable=False,
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.CheckConstraint("step_number >= 1", name="step_number_positive"),
        sa.ForeignKeyConstraint(
            ["execution_id"],
            ["executions.id"],
            name="fk_agent_steps_execution_id_executions",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_agent_steps"),
        sa.UniqueConstraint(
            "execution_id",
            "step_number",
            name="uq_agent_steps_execution_step_number",
        ),
    )
    op.create_index("ix_agent_steps_execution_id", "agent_steps", ["execution_id"])

    op.create_table(
        "tool_invocations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column("server_name", sa.String(length=128), nullable=False),
        sa.Column("tool_name", sa.String(length=128), nullable=False),
        sa.Column("arguments_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "authorization_decision",
            _enum("authorization_decision", *AUTHORIZATION_DECISION_VALUES),
            nullable=False,
        ),
        sa.Column(
            "status",
            _enum("tool_invocation_status", *TOOL_INVOCATION_STATUS_VALUES),
            nullable=False,
        ),
        sa.Column("duration_ms", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("duration_ms >= 0", name="duration_non_negative"),
        sa.ForeignKeyConstraint(
            ["execution_id"],
            ["executions.id"],
            name="fk_tool_invocations_execution_id_executions",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_tool_invocations"),
    )
    op.create_index("ix_tool_invocations_execution_id", "tool_invocations", ["execution_id"])
    op.create_index(
        "ix_tool_invocations_server_tool",
        "tool_invocations",
        ["server_name", "tool_name"],
    )

    op.create_table(
        "patches",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column("base_commit_sha", sa.String(length=64), nullable=False),
        sa.Column("branch_name", sa.String(length=255), nullable=False),
        sa.Column("diff_storage_key", sa.String(length=512), nullable=False),
        sa.Column("diff_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "policy_status",
            _enum("patch_policy_status", *PATCH_POLICY_STATUS_VALUES),
            server_default="pending",
            nullable=False,
        ),
        sa.Column(
            "validation_status",
            _enum("validation_status", *VALIDATION_STATUS_VALUES),
            server_default="pending",
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["execution_id"],
            ["executions.id"],
            name="fk_patches_execution_id_executions",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_patches"),
    )
    op.create_index("ix_patches_execution_id", "patches", ["execution_id"])
    op.create_index("ix_patches_branch_name", "patches", ["branch_name"])

    op.create_table(
        "validation_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column("patch_id", sa.Uuid(), nullable=False),
        sa.Column("suite_name", sa.String(length=255), nullable=False),
        sa.Column(
            "status",
            _enum("validation_status", *VALIDATION_STATUS_VALUES),
            server_default="pending",
            nullable=False,
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("report_reference", sa.String(length=512), nullable=True),
        sa.Column("runner_image_digest", sa.String(length=255), nullable=True),
        sa.ForeignKeyConstraint(
            ["execution_id"],
            ["executions.id"],
            name="fk_validation_runs_execution_id_executions",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["patch_id"],
            ["patches.id"],
            name="fk_validation_runs_patch_id_patches",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_validation_runs"),
    )
    op.create_index("ix_validation_runs_execution_id", "validation_runs", ["execution_id"])
    op.create_index("ix_validation_runs_patch_id", "validation_runs", ["patch_id"])

    op.create_table(
        "audit_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("execution_id", sa.Uuid(), nullable=True),
        sa.Column("actor_type", _enum("actor_type", *ACTOR_TYPE_VALUES), nullable=False),
        sa.Column("actor_id", sa.String(length=255), nullable=False),
        sa.Column("action", sa.String(length=128), nullable=False),
        sa.Column("decision", sa.String(length=64), nullable=True),
        sa.Column(
            "metadata_redacted",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("previous_event_hash", sa.String(length=64), nullable=True),
        sa.Column("event_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["execution_id"],
            ["executions.id"],
            name="fk_audit_events_execution_id_executions",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_audit_events"),
        sa.UniqueConstraint("event_hash", name="uq_audit_events_event_hash"),
    )
    op.create_index("ix_audit_events_execution_id", "audit_events", ["execution_id"])
    op.create_index("ix_audit_events_created_at", "audit_events", ["created_at"])

    # Defence in depth: even a compromised application role cannot rewrite or
    # delete audit history through normal DML. Database ownership and grants
    # remain the primary control.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION prevent_audit_event_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'audit_events is append-only';
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_events_append_only
        BEFORE UPDATE OR DELETE ON audit_events
        FOR EACH ROW
        EXECUTE FUNCTION prevent_audit_event_mutation();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS audit_events_append_only ON audit_events")
    op.execute("DROP FUNCTION IF EXISTS prevent_audit_event_mutation()")
    op.drop_table("validation_runs")
    op.drop_table("patches")
    op.drop_table("tool_invocations")
    op.drop_table("agent_steps")
    op.drop_table("evidence")
    op.drop_table("failure_events")
    op.drop_table("audit_events")
    op.drop_table("executions")
