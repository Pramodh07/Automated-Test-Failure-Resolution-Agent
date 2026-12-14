"""HTTP request and response schemas.

Response models are deliberate read models: they expose workflow metadata but
never raw event payloads, artifacts, prompts or credentials.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from test_resolution.domain.decisions import HumanDecision
from test_resolution.domain.enums import (
    EvidenceClassification,
    EvidenceKind,
    ExecutionState,
    FailureCategory,
    PatchPolicyStatus,
    PullRequestStatus,
    RedactionStatus,
    RiskLevel,
    ValidationGate,
    ValidationStatus,
)


class IngestionAccepted(BaseModel):
    """Returned by the CI ingestion endpoint."""

    model_config = ConfigDict(extra="forbid")

    execution_id: UUID
    status: ExecutionState
    duplicate: bool = Field(
        description="True when the event ID was already accepted; no new execution was created."
    )


class ExecutionStatusResponse(BaseModel):
    """Safe status projection for one execution."""

    model_config = ConfigDict(extra="forbid")

    execution_id: UUID
    event_id: UUID
    status: ExecutionState
    repository: str
    commit_sha: str
    branch: str
    environment: str
    failure_category: FailureCategory | None
    confidence: float | None
    current_stage: str
    retry_count: int
    human_action_required: bool
    pr_reference: str | None
    created_at: datetime
    updated_at: datetime


class EvidenceMetadata(BaseModel):
    """Redacted evidence metadata; never includes storage keys or content."""

    model_config = ConfigDict(extra="forbid")

    evidence_id: UUID
    kind: EvidenceKind
    source: str
    content_hash: str
    size_bytes: int
    mime_type: str
    redaction_status: RedactionStatus
    classification: EvidenceClassification
    created_at: datetime
    expires_at: datetime | None
    content_available: bool


class EvidenceListResponse(BaseModel):
    """Authorized evidence inventory for one execution."""

    model_config = ConfigDict(extra="forbid")

    execution_id: UUID
    items: list[EvidenceMetadata]


class PatchPlanRequest(BaseModel):
    """Structured patch plan supplied by the model or an operator."""

    model_config = ConfigDict(extra="forbid")

    files_allowed_to_change: list[str] = Field(min_length=1, max_length=20)
    intended_behavior: str = Field(min_length=1, max_length=2_000)
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    required_tests: list[str] = Field(min_length=1, max_length=20)
    prohibited_changes: list[str] = Field(default_factory=list, max_length=20)
    declared_risk_level: RiskLevel = RiskLevel.MEDIUM


class PatchSubmitRequest(BaseModel):
    """Plan plus unified diff; the server owns every safety decision."""

    model_config = ConfigDict(extra="forbid")

    plan: PatchPlanRequest
    diff: str = Field(min_length=1)


class PatchResponse(BaseModel):
    """Safe projection of a persisted patch and its sandbox lifecycle."""

    model_config = ConfigDict(extra="forbid")

    patch_id: UUID
    execution_id: UUID
    status: ExecutionState
    policy_status: PatchPolicyStatus
    risk_level: RiskLevel
    policy_reasons: list[str]
    protected_categories: list[str]
    changed_files: list[str]
    lines_added: int
    lines_removed: int
    diff_hash: str
    base_commit_sha: str
    sandbox_reference: str | None
    cleaned_up: bool
    human_review_required: bool


class ValidationRequest(BaseModel):
    """Optional explicit patch selection for deterministic validation."""

    model_config = ConfigDict(extra="forbid")

    patch_id: UUID | None = None


class ValidationRunSchema(BaseModel):
    """Safe projection of one deterministic suite result."""

    model_config = ConfigDict(extra="forbid")

    suite_name: str
    gate: ValidationGate
    mandatory: bool
    attempt: int
    status: ValidationStatus
    exit_code: int | None
    duration_ms: int
    output_bytes: int
    truncated: bool
    started_at: datetime
    completed_at: datetime | None
    report_available: bool


class ValidationResponse(BaseModel):
    """Aggregate deterministic validation outcome for one patch."""

    model_config = ConfigDict(extra="forbid")

    execution_id: UUID
    patch_id: UUID
    execution_status: ExecutionState
    validation_status: ValidationStatus
    attempt: int
    suites: list[ValidationRunSchema]
    human_review_required: bool


class PullRequestResponse(BaseModel):
    """Safe projection of an agent-created pull request."""

    model_config = ConfigDict(extra="forbid")

    pull_request_id: UUID
    execution_id: UUID
    patch_id: UUID
    provider: str
    repository: str
    base_branch: str
    head_branch: str
    number: int
    url: str
    title: str
    status: PullRequestStatus
    body_hash: str
    validation_status: ValidationStatus
    created_at: datetime


class DecisionRequest(BaseModel):
    """A reviewer's decision after inspecting the pull request and report."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    decision: HumanDecision
    rationale: str = Field(min_length=3, max_length=2_000)


class DecisionResponse(BaseModel):
    """Result of a recorded human decision."""

    model_config = ConfigDict(extra="forbid")

    execution_id: UUID
    decision: HumanDecision
    status: ExecutionState
    pr_reference: str | None
    updated_at: datetime
