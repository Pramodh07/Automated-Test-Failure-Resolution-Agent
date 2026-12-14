"""Workflow errors shared by application services and persistence adapters."""

from __future__ import annotations


class WorkflowError(Exception):
    """Base class for recoverable workflow failures."""


class ExecutionNotFoundError(WorkflowError):
    """The requested execution does not exist."""


class ConcurrentTransitionError(WorkflowError):
    """Another worker changed the execution state first."""


class FailureEventMissingError(WorkflowError):
    """An execution exists but its normalized event payload is absent."""


class InvalidEventError(ValueError):
    """The submitted event failed schema or semantic validation."""


class DuplicateEventConflictError(WorkflowError):
    """An event ID was reused with a different payload."""


class QueueJobError(WorkflowError):
    """A queue job could not be processed."""


class EvidenceError(WorkflowError):
    """Base class for evidence collection failures."""


class EvidenceValidationError(EvidenceError):
    """An artifact is invalid, oversized or unsupported.

    These failures are permanent: retrying the same artifact cannot succeed, so
    the worker records a safe rejection instead of burning the retry budget.
    """

    code = "invalid_evidence"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class InvalidArtifactReferenceError(EvidenceValidationError):
    code = "invalid_reference"


class UnsupportedArtifactTypeError(EvidenceValidationError):
    code = "unsupported_mime_type"


class ArtifactTooLargeError(EvidenceValidationError):
    code = "artifact_too_large"


class EmptyArtifactError(EvidenceValidationError):
    code = "empty_artifact"


class RedactionError(EvidenceValidationError):
    code = "redaction_failed"


class ArtifactNotFoundError(EvidenceError):
    """An optional artifact reference has no object in the source store."""


class ArtifactSourceUnavailableError(EvidenceError):
    """The artifact source could not be reached; retry is appropriate."""


class ObjectStorageUnavailableError(EvidenceError):
    """The object storage backend rejected or could not serve a request."""


class LlmError(WorkflowError):
    """Base class for model-gateway failures.

    Messages deliberately contain no prompt or response content: provider
    payloads can include sensitive data and must never reach logs or audit rows.
    """

    code = "llm_error"


class LlmInputTooLargeError(LlmError):
    """A prompt exceeded the configured size budget."""

    code = "llm_input_too_large"


class LlmOutputError(LlmError):
    """The provider returned malformed, oversized or schema-invalid output."""

    code = "llm_invalid_output"


class LlmUnavailableError(LlmError):
    """The provider was unavailable after bounded retries."""

    code = "llm_unavailable"


class LlmBudgetExceededError(LlmError):
    """The per-execution call or cost budget is exhausted."""

    code = "llm_budget_exceeded"


class LlmRateLimitError(LlmError):
    """The gateway could not obtain a rate-limit slot in time."""

    code = "llm_rate_limited"


class LlmProviderError(LlmError):
    """Base class for errors raised by a provider adapter."""


class LlmTransientError(LlmProviderError):
    """A provider error that may succeed on retry (timeout, 429, 5xx)."""

    code = "llm_transient_error"


class LlmPermanentError(LlmProviderError):
    """A provider error that will not succeed on retry (auth, bad request)."""

    code = "llm_permanent_error"


class ClassificationValidationError(WorkflowError):
    """A model classification failed evidence or policy validation."""

    code = "invalid_classification"


class ToolError(WorkflowError):
    """Base class for MCP tool invocation failures.

    Messages never include tool output or argument values: both are untrusted
    and may contain sensitive data.
    """

    code = "tool_error"


class McpDisabledError(ToolError):
    """MCP tools are disabled by configuration."""

    code = "mcp_disabled"


class ToolNotRegisteredError(ToolError):
    """The requested tool is not in the server-side registry."""

    code = "tool_not_registered"


class ToolServerNotAllowedError(ToolError):
    """The requested MCP server is not on the allowlist."""

    code = "tool_server_not_allowed"


class ToolArgumentError(ToolError):
    """Tool arguments failed strict schema validation."""

    code = "tool_invalid_arguments"


class ToolBudgetExceededError(ToolError):
    """The per-execution MCP call budget is exhausted."""

    code = "tool_budget_exceeded"


class ToolUnavailableError(ToolError):
    """The tool server was unavailable after bounded retries."""

    code = "tool_unavailable"


class ToolOutputError(ToolError):
    """A tool returned malformed or invalid output."""

    code = "tool_invalid_output"


class ToolTransientError(ToolError):
    """A tool failure that may succeed on retry (timeout, transport error)."""

    code = "tool_transient_error"


class ToolPermanentError(ToolError):
    """A tool failure that will not succeed on retry (bad request, denied)."""

    code = "tool_permanent_error"


class PatchError(WorkflowError):
    """Base class for patch planning, policy and sandbox failures.

    Messages never include diff content, secret matches or file contents: those
    are untrusted and may carry sensitive data. Use ``code`` and structured
    audit metadata instead.
    """

    code = "patch_error"


class PatchDisabledError(PatchError):
    """Patch creation is disabled by configuration."""

    code = "patch_disabled"


class PatchStateError(PatchError):
    """The execution is not in a state that accepts patch work."""

    code = "patch_invalid_state"


class PatchValidationError(PatchError):
    """A unified diff or patch plan failed structural validation."""

    code = "patch_invalid"


class PatchPolicyDeniedError(PatchError):
    """Deterministic patch policy denied the change."""

    code = "patch_policy_denied"


class PatchSecurityReviewError(PatchError):
    """The change touches a protected financial/security path."""

    code = "patch_requires_security_review"


class SandboxError(PatchError):
    """Base class for sandbox lifecycle failures."""

    code = "sandbox_error"


class SandboxUnavailableError(SandboxError):
    """The approved base workspace is missing or unreadable."""

    code = "sandbox_unavailable"


class SandboxCleanupError(SandboxError):
    """A disposable workspace could not be verified as destroyed."""

    code = "sandbox_cleanup_failed"


class ValidationError(WorkflowError):
    """Base class for deterministic validation failures.

    Messages never contain suite output or command arguments that may carry
    sensitive data. Use ``code`` and structured audit metadata instead.
    """

    code = "validation_error"


class ValidationDisabledError(ValidationError):
    """Validation is disabled by configuration."""

    code = "validation_disabled"


class ValidationConfigurationError(ValidationError):
    """The approved validation suite plan is missing or incomplete."""

    code = "validation_not_configured"


class ValidationStateError(ValidationError):
    """The execution or patch is not in a state that accepts validation."""

    code = "validation_invalid_state"


class ValidationIntegrityError(ValidationError):
    """The stored patch no longer matches its pinned hash or policy decision."""

    code = "validation_integrity_failed"


class PullRequestError(WorkflowError):
    """Base class for pull-request creation failures."""

    code = "pull_request_error"


class PullRequestDisabledError(PullRequestError):
    """Pull-request creation is disabled by configuration."""

    code = "pull_request_disabled"


class PullRequestStateError(PullRequestError):
    """The execution has not passed validation or is in the wrong state."""

    code = "pull_request_invalid_state"


class PullRequestValidationError(PullRequestError):
    """Deterministic validation did not pass, so no PR may be created."""

    code = "pull_request_validation_failed"


class PullRequestProviderError(PullRequestError):
    """The configured source-control provider failed or is unsupported."""

    code = "pull_request_provider_error"


class HumanDecisionError(WorkflowError):
    """Base class for human review decision failures."""

    code = "human_decision_error"


class HumanDecisionDisabledError(HumanDecisionError):
    """Human decisions are disabled or no decision token is configured."""

    code = "human_decision_disabled"


class HumanDecisionStateError(HumanDecisionError):
    """The execution is not awaiting a human decision."""

    code = "human_decision_invalid_state"


class HumanDecisionIdentityError(HumanDecisionError):
    """The presented identity is malformed, reserved or not authorized."""

    code = "human_decision_identity_rejected"
