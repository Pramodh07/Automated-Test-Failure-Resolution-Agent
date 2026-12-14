"""Domain enumerations shared by every layer.

These values are part of the system's contract: they are persisted in
PostgreSQL and exposed through the API. Changing a value requires a database
migration and an explicit compatibility review.
"""

from __future__ import annotations

from enum import StrEnum


class ExecutionState(StrEnum):
    """States of the deterministic workflow state machine.

    See :mod:`test_resolution.domain.state_machine` for the legal transitions.
    """

    RECEIVED = "received"
    VALIDATING_EVENT = "validating_event"
    REJECTED = "rejected"
    QUEUED = "queued"
    COLLECTING_EVIDENCE = "collecting_evidence"
    CLASSIFYING = "classifying"
    INVESTIGATING = "investigating"
    PATCH_PLANNING = "patch_planning"
    POLICY_CHECK = "policy_check"
    PATCHING = "patching"
    VALIDATING = "validating"
    PR_READY = "pr_ready"
    PR_CREATED = "pr_created"
    HUMAN_REVIEW = "human_review"
    APPROVED = "approved"
    CHANGES_REQUESTED = "changes_requested"
    CLOSED = "closed"
    BLOCKED = "blocked"
    NEEDS_HUMAN_REVIEW = "needs_human_review"
    FAILED = "failed"


class FailureCategory(StrEnum):
    """Root-cause classification. ``UNKNOWN`` is a valid, safe outcome."""

    APPLICATION_BUG = "application_bug"
    TEST_DEFECT = "test_defect"
    FLAKY_TEST = "flaky_test"
    TEST_DATA = "test_data"
    ENVIRONMENT = "environment"
    INFRASTRUCTURE = "infrastructure"
    SECURITY_RELATED = "security_related"
    UNKNOWN = "unknown"


class ActorType(StrEnum):
    """Identity class recorded on state transitions and audit events."""

    SERVICE = "service"
    AGENT = "agent"
    HUMAN = "human"
    SYSTEM = "system"


class EvidenceKind(StrEnum):
    """Supported evidence artifact categories."""

    PLAYWRIGHT_REPORT = "playwright_report"
    TRACE = "trace"
    SCREENSHOT = "screenshot"
    CONSOLE_LOG = "console_log"
    NETWORK_LOG = "network_log"
    APPLICATION_LOG = "application_log"
    COMMIT_DIFF = "commit_diff"
    SOURCE_FILE = "source_file"
    TEST_FILE = "test_file"
    RUNBOOK = "runbook"
    OTHER = "other"


class RedactionStatus(StrEnum):
    """Lifecycle of sensitive-data handling for an evidence artifact."""

    PENDING = "pending"
    REDACTED = "redacted"
    NOT_REQUIRED = "not_required"
    FAILED = "failed"


class EvidenceClassification(StrEnum):
    """Data classification. Everything defaults to the most restrictive tier."""

    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    RESTRICTED = "restricted"


class AgentStepType(StrEnum):
    """Durable, replayable unit of agent work. Never stores chain-of-thought."""

    EVIDENCE_COLLECTION = "evidence_collection"
    CLASSIFICATION = "classification"
    INVESTIGATION = "investigation"
    PATCH_PLANNING = "patch_planning"
    PATCHING = "patching"
    VALIDATION = "validation"
    PR_CREATION = "pr_creation"


class StepStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"


class AuthorizationDecision(StrEnum):
    """Result of a server-side tool authorization check."""

    ALLOW = "allow"
    DENY = "deny"


class ToolInvocationStatus(StrEnum):
    SUCCESS = "success"
    ERROR = "error"
    DENIED = "denied"
    TIMEOUT = "timeout"


class PatchPolicyStatus(StrEnum):
    PENDING = "pending"
    ALLOWED = "allowed"
    DENIED = "denied"
    REQUIRES_SECURITY_REVIEW = "requires_security_review"


class RiskLevel(StrEnum):
    """Server-assigned risk of a proposed patch.

    The order matters: a model-declared risk can only be raised, never lowered,
    by deterministic policy evaluation.
    """

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class ValidationStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"
    ERROR = "error"


class ValidationGate(StrEnum):
    """Deterministic validation category required before a PR may be created.

    The gate is configuration, never a model choice. A repository's approved
    suite set must explicitly cover the mandatory gates; the service fails
    closed when coverage is missing.
    """

    STATIC_ANALYSIS = "static_analysis"
    TYPE_CHECK = "type_check"
    UNIT_TESTS = "unit_tests"
    PREVIOUSLY_FAILING_TEST = "previously_failing_test"
    REGRESSION = "regression"
    SECURITY = "security"
    PATCH_APPLICATION = "patch_application"
    POLICY = "policy"
    SECRET_SCAN = "secret_scan"  # noqa: S105 - enum value, not a credential


class PullRequestStatus(StrEnum):
    """Lifecycle of an agent-created pull request.

    The agent only ever creates open pull requests. It never merges, deploys or
    changes branch protection.
    """

    OPEN = "open"
    CLOSED = "closed"


class JobStage(StrEnum):
    """Durable workflow stage executed by a worker.

    Each stage is idempotent: a reclaimed job re-checks persisted state before
    performing any side effect.
    """

    VALIDATE_EVENT = "validate_event"
    COLLECT_EVIDENCE = "collect_evidence"
    CLASSIFY_FAILURE = "classify_failure"
    INVESTIGATE = "investigate"


class JobStatus(StrEnum):
    """Lifecycle of a durable queue job."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    DEAD_LETTER = "dead_letter"
