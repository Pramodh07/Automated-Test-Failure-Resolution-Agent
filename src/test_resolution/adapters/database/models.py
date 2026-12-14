"""SQLAlchemy ORM models for the durable workflow store.

The schema mirrors section 7 of the specification. Large artifacts never live
in the database: only opaque storage keys, hashes and redacted metadata are
persisted.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy import Enum as SqlEnum
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from test_resolution.adapters.database.base import Base
from test_resolution.domain.enums import (
    ActorType,
    AgentStepType,
    AuthorizationDecision,
    EvidenceClassification,
    EvidenceKind,
    ExecutionState,
    FailureCategory,
    JobStage,
    JobStatus,
    PatchPolicyStatus,
    PullRequestStatus,
    RedactionStatus,
    RiskLevel,
    StepStatus,
    ToolInvocationStatus,
    ValidationGate,
    ValidationStatus,
)


def _enum(enum_type: type[StrEnum], name: str, *, length: int = 32) -> SqlEnum:
    """Store enum *values* (not member names) in a portable VARCHAR + CHECK."""

    return SqlEnum(
        enum_type,
        name=name,
        native_enum=False,
        create_constraint=True,
        validate_strings=True,
        length=length,
        values_callable=lambda members: [member.value for member in members],
    )


def _json() -> JSON:
    return JSON().with_variant(JSONB(), "postgresql")


class Execution(Base):
    """One workflow initiated by a CI failure event."""

    __tablename__ = "executions"
    __table_args__ = (
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="confidence_range",
        ),
        CheckConstraint("attempt_count >= 0", name="attempt_count_non_negative"),
        CheckConstraint("llm_call_count >= 0", name="llm_call_count_non_negative"),
        CheckConstraint("llm_cost_usd >= 0", name="llm_cost_non_negative"),
        CheckConstraint("mcp_call_count >= 0", name="mcp_call_count_non_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, unique=True)
    repository_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    commit_sha: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    branch: Mapped[str] = mapped_column(String(255), nullable=False)
    ci_run_id: Mapped[str] = mapped_column(String(255), nullable=False)
    environment: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[ExecutionState] = mapped_column(
        _enum(ExecutionState, "execution_state"),
        nullable=False,
        default=ExecutionState.RECEIVED,
        server_default=ExecutionState.RECEIVED.value,
        index=True,
    )
    failure_category: Mapped[FailureCategory | None] = mapped_column(
        _enum(FailureCategory, "failure_category"), nullable=True
    )
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    correlation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    pr_reference: Mapped[str | None] = mapped_column(String(512), nullable=True)
    failure_signature: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    llm_call_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    llm_cost_usd: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default=text("0")
    )
    mcp_call_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class FailureEventRecord(Base):
    """Sanitized normalized event payload and its content hash."""

    __tablename__ = "failure_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    execution_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("executions.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    schema_version: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(_json(), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Evidence(Base):
    """Metadata for an artifact held in encrypted object storage."""

    __tablename__ = "evidence"
    __table_args__ = (
        UniqueConstraint(
            "execution_id",
            "kind",
            "content_hash",
            name="uq_evidence_execution_kind_content_hash",
        ),
        CheckConstraint("size_bytes >= 0", name="size_bytes_non_negative"),
        Index("ix_evidence_expires_at", "expires_at"),
        Index("ix_evidence_execution_created_at", "execution_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    execution_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("executions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    kind: Mapped[EvidenceKind] = mapped_column(_enum(EvidenceKind, "evidence_kind"), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    source: Mapped[str] = mapped_column(String(255), nullable=False)
    source_reference: Mapped[str] = mapped_column(String(256), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    size_bytes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    redaction_status: Mapped[RedactionStatus] = mapped_column(
        _enum(RedactionStatus, "redaction_status"),
        nullable=False,
        default=RedactionStatus.PENDING,
        server_default=RedactionStatus.PENDING.value,
    )
    classification: Mapped[EvidenceClassification] = mapped_column(
        _enum(EvidenceClassification, "evidence_classification"),
        nullable=False,
        default=EvidenceClassification.RESTRICTED,
        server_default=EvidenceClassification.RESTRICTED.value,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentStep(Base):
    """Durable step record. Stores conclusions and references, never reasoning."""

    __tablename__ = "agent_steps"
    __table_args__ = (
        UniqueConstraint(
            "execution_id", "step_number", name="uq_agent_steps_execution_step_number"
        ),
        CheckConstraint("step_number >= 1", name="step_number_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    execution_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("executions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    step_number: Mapped[int] = mapped_column(Integer, nullable=False)
    step_type: Mapped[AgentStepType] = mapped_column(
        _enum(AgentStepType, "agent_step_type"), nullable=False
    )
    input_reference: Mapped[str | None] = mapped_column(String(512), nullable=True)
    output_reference: Mapped[str | None] = mapped_column(String(512), nullable=True)
    status: Mapped[StepStatus] = mapped_column(
        _enum(StepStatus, "step_status"),
        nullable=False,
        default=StepStatus.PENDING,
        server_default=StepStatus.PENDING.value,
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ToolInvocation(Base):
    """Auditable record of one allowed MCP tool call."""

    __tablename__ = "tool_invocations"
    __table_args__ = (
        Index("ix_tool_invocations_server_tool", "server_name", "tool_name"),
        CheckConstraint("duration_ms >= 0", name="duration_non_negative"),
        CheckConstraint("output_bytes >= 0", name="output_bytes_non_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    execution_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("executions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    server_name: Mapped[str] = mapped_column(String(128), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    actor_id: Mapped[str] = mapped_column(
        String(128), nullable=False, server_default=text("'tool-invoker'")
    )
    arguments_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    authorization_decision: Mapped[AuthorizationDecision] = mapped_column(
        _enum(AuthorizationDecision, "authorization_decision"), nullable=False
    )
    status: Mapped[ToolInvocationStatus] = mapped_column(
        _enum(ToolInvocationStatus, "tool_invocation_status"), nullable=False
    )
    duration_ms: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    response_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    output_bytes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Patch(Base):
    """A proposed unified diff and its policy/validation lifecycle."""

    __tablename__ = "patches"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    execution_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("executions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    base_commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    branch_name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    diff_storage_key: Mapped[str] = mapped_column(String(512), nullable=False)
    diff_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    plan_json: Mapped[dict[str, Any]] = mapped_column(
        _json(), nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    risk_level: Mapped[RiskLevel] = mapped_column(
        _enum(RiskLevel, "risk_level"),
        nullable=False,
        default=RiskLevel.LOW,
        server_default=RiskLevel.LOW.value,
    )
    policy_reasons: Mapped[list[str]] = mapped_column(
        _json(), nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    protected_categories: Mapped[list[str]] = mapped_column(
        _json(), nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    changed_files: Mapped[list[str]] = mapped_column(
        _json(), nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    lines_added: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    lines_removed: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    sandbox_reference: Mapped[str | None] = mapped_column(String(255), nullable=True)
    base_tree_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cleaned_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    policy_status: Mapped[PatchPolicyStatus] = mapped_column(
        _enum(PatchPolicyStatus, "patch_policy_status"),
        nullable=False,
        default=PatchPolicyStatus.PENDING,
        server_default=PatchPolicyStatus.PENDING.value,
    )
    validation_status: Mapped[ValidationStatus] = mapped_column(
        _enum(ValidationStatus, "validation_status"),
        nullable=False,
        default=ValidationStatus.PENDING,
        server_default=ValidationStatus.PENDING.value,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ValidationRun(Base):
    """One deterministic validation suite execution for a patch attempt."""

    __tablename__ = "validation_runs"
    __table_args__ = (
        UniqueConstraint(
            "patch_id",
            "suite_name",
            "attempt",
            name="uq_validation_runs_patch_suite_attempt",
        ),
        CheckConstraint("attempt >= 1", name="attempt_positive"),
        CheckConstraint("duration_ms >= 0", name="duration_non_negative"),
        CheckConstraint("output_bytes >= 0", name="output_bytes_non_negative"),
        Index("ix_validation_runs_patch_attempt", "patch_id", "attempt"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    execution_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("executions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    patch_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("patches.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    suite_name: Mapped[str] = mapped_column(String(255), nullable=False)
    gate: Mapped[ValidationGate] = mapped_column(
        _enum(ValidationGate, "validation_gate"),
        nullable=False,
        default=ValidationGate.UNIT_TESTS,
        server_default=ValidationGate.UNIT_TESTS.value,
    )
    mandatory: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    status: Mapped[ValidationStatus] = mapped_column(
        _enum(ValidationStatus, "validation_status"),
        nullable=False,
        default=ValidationStatus.PENDING,
        server_default=ValidationStatus.PENDING.value,
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    output_bytes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    report_reference: Mapped[str | None] = mapped_column(String(512), nullable=True)
    runner_image_digest: Mapped[str | None] = mapped_column(String(255), nullable=True)


class PullRequest(Base):
    """Agent-created pull request, deduplicated by stable head branch."""

    __tablename__ = "pull_requests"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "repository",
            "head_branch",
            name="uq_pull_requests_provider_repository_head_branch",
        ),
        CheckConstraint("number >= 1", name="number_positive"),
        Index("ix_pull_requests_execution_created_at", "execution_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    execution_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("executions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    patch_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("patches.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    repository: Mapped[str] = mapped_column(String(255), nullable=False)
    base_branch: Mapped[str] = mapped_column(String(255), nullable=False)
    head_branch: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    external_id: Mapped[str] = mapped_column(String(255), nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    url: Mapped[str] = mapped_column(String(1_024), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    body_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[PullRequestStatus] = mapped_column(
        _enum(PullRequestStatus, "pull_request_status"),
        nullable=False,
        default=PullRequestStatus.OPEN,
        server_default=PullRequestStatus.OPEN.value,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AuditEvent(Base):
    """Append-only audit record protected by a database trigger and hash chain."""

    __tablename__ = "audit_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    execution_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("executions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    actor_type: Mapped[ActorType] = mapped_column(_enum(ActorType, "actor_type"), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(255), nullable=False)
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    decision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    metadata_redacted: Mapped[dict[str, Any]] = mapped_column(
        _json(), nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    previous_event_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    event_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )


class QueueJob(Base):
    """Durable transactional-outbox job consumed by workflow workers.

    The row is inserted in the same transaction as the execution, so a job can
    never be lost between accepting a webhook and making work available. Leases
    allow a crashed worker's job to be reclaimed after expiry.
    """

    __tablename__ = "queue_jobs"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_queue_jobs_idempotency_key"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint("max_attempts >= 1", name="max_attempts_positive"),
        Index("ix_queue_jobs_status_available_at", "status", "available_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    execution_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("executions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    stage: Mapped[JobStage] = mapped_column(_enum(JobStage, "job_stage"), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        _json(), nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    status: Mapped[JobStatus] = mapped_column(
        _enum(JobStatus, "job_status"),
        nullable=False,
        default=JobStatus.PENDING,
        server_default=JobStatus.PENDING.value,
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5, server_default=text("5")
    )
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
