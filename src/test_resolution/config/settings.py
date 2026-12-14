"""Typed application settings.

Unknown or unsafe configuration fails closed at startup. Development defaults
are intentionally conservative; production values must be injected by the
organization's secret manager and validated by platform review.
"""

from __future__ import annotations

import re
from enum import StrEnum
from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from test_resolution.domain.validation import ValidationSuiteSet, parse_validation_suites


class AppEnvironment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class LogLevel(StrEnum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


_ALLOWED_SERVER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,254}$")
_ALLOWED_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ALLOWED_BRANCH_ENTRY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,253}(?:/\*)?$")
_ALLOWED_PATCH_PATH_ENTRY = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*(?:/\*)?$")


def _split_allowlist(raw: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in raw.split(",") if item.strip())


class Settings(BaseSettings):
    """Runtime configuration for every process (API, worker, migrations)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        validate_default=True,
    )

    app_env: AppEnvironment = AppEnvironment.LOCAL
    log_level: LogLevel = LogLevel.INFO
    service_name: str = Field(
        default="automated-test-resolution-agent", min_length=1, max_length=128
    )

    observability_enabled: bool = True
    metrics_enabled: bool = True
    otel_service_namespace: str = Field(default="test-resolution", min_length=1, max_length=128)
    otel_traces_exporter: Literal["none", "otlp"] = "none"
    otel_exporter_otlp_endpoint: str = ""
    otel_traces_sample_ratio: float = Field(default=0.1, ge=0.0, le=1.0)
    # The API serves /metrics on its HTTP port. The worker has no HTTP server, so
    # it can expose a dedicated read-only Prometheus scrape listener. Off by
    # default; bind to a private interface and restrict it with a network policy.
    worker_metrics_enabled: bool = False
    worker_metrics_host: str = "127.0.0.1"
    worker_metrics_port: int = Field(default=9101, ge=1, le=65535)

    database_url: str = "postgresql+asyncpg://app:app@localhost:5432/test_agent"

    queue_backend: Literal["local", "sqs", "rabbitmq", "kafka"] = "local"
    object_storage_backend: Literal["local", "s3"] = "local"
    s3_endpoint_url: str = ""
    s3_bucket: str = ""
    s3_region: str = "us-east-1"
    s3_access_key_id: SecretStr = SecretStr("")
    s3_secret_access_key: SecretStr = SecretStr("")
    s3_force_path_style: bool = True
    s3_timeout_seconds: float = Field(default=10.0, gt=0, le=120)

    llm_provider: Literal["mock", "openai", "azure_openai"] = "mock"
    llm_model: str = Field(default="approved-model-name", min_length=1, max_length=128)
    llm_api_key: SecretStr = SecretStr("")
    llm_base_url: str = "https://api.openai.com/v1"
    llm_timeout_seconds: float = Field(default=30.0, gt=0, le=600)
    llm_max_attempts: int = Field(default=3, ge=1, le=10)
    llm_retry_base_seconds: float = Field(default=1.0, ge=0, le=60)
    llm_max_requests_per_minute: int = Field(default=60, ge=1, le=10_000)
    llm_max_prompt_chars: int = Field(default=60_000, ge=1_000, le=1_000_000)
    llm_max_response_chars: int = Field(default=20_000, ge=1_000, le=1_000_000)
    llm_max_output_tokens: int = Field(default=2_000, ge=1, le=100_000)
    llm_input_cost_per_1k_tokens: float = Field(default=0.0, ge=0, le=1_000_000)
    llm_output_cost_per_1k_tokens: float = Field(default=0.0, ge=0, le=1_000_000)
    llm_max_evidence_items: int = Field(default=20, ge=1, le=100)
    llm_max_evidence_chars_per_item: int = Field(default=8_000, ge=100, le=100_000)
    llm_max_evidence_chars_total: int = Field(default=40_000, ge=1_000, le=1_000_000)
    llm_min_confidence_for_investigation: float = Field(default=0.7, ge=0, le=1)
    llm_max_calls_per_execution: int = Field(default=8, ge=1, le=1_000)
    llm_max_cost_per_execution: float = Field(default=1.00, ge=0, le=1_000_000)

    mcp_enabled: bool = False
    mcp_allowed_servers: str = ""
    mcp_client_backend: Literal["local"] = "local"
    mcp_timeout_seconds: float = Field(default=10.0, gt=0, le=300)
    mcp_max_response_bytes: int = Field(default=256_000, ge=1_000, le=10_000_000)
    mcp_max_records: int = Field(default=50, ge=1, le=500)
    mcp_retry_attempts: int = Field(default=1, ge=0, le=5)
    mcp_retry_base_seconds: float = Field(default=0.5, ge=0, le=60)
    runbook_root: str = "docs/runbooks"
    repository_workspace_root: str = "var/repository"

    git_provider: Literal["mock", "github", "gitlab"] = "mock"
    git_allowed_repositories: str = ""
    git_allowed_branches: str = ""
    git_api_base_url: str = ""
    git_api_token: SecretStr = SecretStr("")
    git_api_timeout_seconds: float = Field(default=10.0, gt=0, le=120)

    max_workflow_duration_seconds: int = Field(default=900, ge=1, le=86_400)
    max_mcp_calls_per_execution: int = Field(default=20, ge=0, le=100_000)
    max_evidence_bytes: int = Field(default=20_000_000, ge=1, le=1_000_000_000)
    max_evidence_bytes_per_execution: int = Field(default=50_000_000, ge=1, le=2_000_000_000)
    max_evidence_items_per_execution: int = Field(default=50, ge=1, le=10_000)
    evidence_retention_days: int = Field(default=30, ge=1, le=3_650)
    object_storage_root: str = "var/object-store"
    artifact_source_root: str = "var/artifacts"
    max_patch_files: int = Field(default=5, ge=0, le=10_000)
    max_patch_lines: int = Field(default=300, ge=0, le=1_000_000)
    max_patch_bytes: int = Field(default=1_048_576, ge=1_024, le=100_000_000)
    max_validation_retries: int = Field(default=1, ge=0, le=10)

    patch_allowed_paths: str = ""
    sandbox_backend: Literal["local"] = "local"
    sandbox_root: str = "var/sandboxes"
    sandbox_max_files: int = Field(default=20_000, ge=1, le=1_000_000)
    sandbox_max_total_bytes: int = Field(default=200_000_000, ge=1, le=10_000_000_000)
    sandbox_max_file_bytes: int = Field(default=5_000_000, ge=1, le=1_000_000_000)

    redaction_enabled: bool = True
    patch_creation_enabled: bool = False
    pr_creation_enabled: bool = False
    # Shadow mode runs ingestion, evidence collection and classification against
    # real failures without creating patches, pull requests or human decisions.
    # It is the approved Stage 1 rollout mode.
    shadow_mode_enabled: bool = False

    validation_enabled: bool = False
    validation_suites: str = ""
    validation_runner_backend: Literal["local"] = "local"
    validation_max_output_bytes: int = Field(default=512_000, ge=1_000, le=10_000_000)
    validation_runner_image_digest: str = ""
    pr_base_branch: str = "main"
    pr_head_branch_prefix: str = "agent/test-resolution"

    human_decisions_enabled: bool = False
    human_decision_token: SecretStr = SecretStr("")
    # Signed reviewer assertions from the authenticating proxy. Required outside
    # local/test so a bare X-Human-Actor header is never trusted in production.
    human_assertion_secret: SecretStr = SecretStr("")
    human_assertion_issuer: str = Field(
        default="test-resolution-auth-proxy", min_length=1, max_length=255
    )
    human_assertion_audience: str = Field(
        default="test-resolution-agent", min_length=1, max_length=255
    )
    human_assertion_max_age_seconds: int = Field(default=300, ge=30, le=900)
    human_required_role: str = Field(
        default="test-resolution-approver",
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
    )
    human_allowed_origins: str = ""

    # SIEM audit export. The exporter is a separate operator process; the API
    # and worker never block on it. A production feed must be HTTPS and signed.
    audit_export_enabled: bool = False
    audit_export_endpoint: str = ""
    audit_export_signing_key: SecretStr = SecretStr("")
    audit_export_allow_insecure_http: bool = False
    audit_export_batch_size: int = Field(default=200, ge=1, le=1_000)
    audit_export_max_batches: int = Field(default=20, ge=0, le=1_000)

    ci_webhook_secret: SecretStr = SecretStr("")
    ci_webhook_timestamp_tolerance_seconds: int = Field(default=300, ge=1, le=3_600)
    max_webhook_bytes: int = Field(default=1_000_000, ge=1, le=50_000_000)
    api_auth_token: SecretStr = SecretStr("")
    api_evidence_read_token: SecretStr = SecretStr("")

    queue_poll_interval_seconds: float = Field(default=1.0, gt=0, le=60)
    queue_lease_seconds: int = Field(default=60, ge=5, le=3_600)
    queue_max_attempts: int = Field(default=5, ge=1, le=100)
    queue_retry_base_seconds: float = Field(default=2.0, ge=0.1, le=3_600)
    queue_batch_size: int = Field(default=10, ge=1, le=100)

    @field_validator("otel_exporter_otlp_endpoint")
    @classmethod
    def _otlp_endpoint_is_safe(cls, value: str) -> str:
        if not value.strip():
            return ""
        parsed = urlparse(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            msg = (
                "OTEL_EXPORTER_OTLP_ENDPOINT must be an http(s) URL without "
                "credentials, query or fragment"
            )
            raise ValueError(msg)
        return value.rstrip("/")

    @field_validator("otel_service_namespace")
    @classmethod
    def _otel_namespace_is_safe(cls, value: str) -> str:
        if not value.strip():
            msg = "OTEL_SERVICE_NAMESPACE must not be blank"
            raise ValueError(msg)
        return value.strip()

    @field_validator("audit_export_endpoint")
    @classmethod
    def _audit_export_endpoint_is_safe(cls, value: str) -> str:
        if not value.strip():
            return ""
        parsed = urlparse(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            msg = (
                "AUDIT_EXPORT_ENDPOINT must be an http(s) URL without "
                "credentials, query or fragment"
            )
            raise ValueError(msg)
        return value.rstrip("/")

    @field_validator("git_api_base_url")
    @classmethod
    def _git_api_base_url_is_safe(cls, value: str) -> str:
        if not value.strip():
            return ""
        parsed = urlparse(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            msg = "GIT_API_BASE_URL must be an http(s) URL without credentials, query or fragment"
            raise ValueError(msg)
        return value.rstrip("/")

    @field_validator("s3_endpoint_url")
    @classmethod
    def _s3_endpoint_is_safe(cls, value: str) -> str:
        if not value.strip():
            return ""
        parsed = urlparse(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            msg = "S3_ENDPOINT_URL must be an http(s) URL without credentials, query or fragment"
            raise ValueError(msg)
        return value.rstrip("/")

    @field_validator("s3_bucket")
    @classmethod
    def _s3_bucket_is_safe(cls, value: str) -> str:
        if not value.strip():
            return ""
        if not re.fullmatch(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", value):
            msg = "S3_BUCKET must be a valid lowercase bucket name"
            raise ValueError(msg)
        return value

    @field_validator("human_allowed_origins")
    @classmethod
    def _human_origins_are_safe(cls, value: str) -> str:
        for item in _split_allowlist(value):
            parsed = urlparse(item)
            if (
                parsed.scheme not in {"https", "http"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path not in {"", "/"}
                or parsed.query
                or parsed.fragment
            ):
                msg = (
                    "HUMAN_ALLOWED_ORIGINS entries must be bare http(s) origins separated by commas"
                )
                raise ValueError(msg)
            if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost"}:
                msg = "plain-http human origins are only allowed for localhost"
                raise ValueError(msg)
        return value

    @field_validator("database_url")
    @classmethod
    def _database_url_is_async_postgres(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme != "postgresql+asyncpg":
            msg = "DATABASE_URL must use the postgresql+asyncpg driver"
            raise ValueError(msg)
        if not parsed.hostname or not parsed.path or parsed.path == "/":
            msg = "DATABASE_URL must include a host and database name"
            raise ValueError(msg)
        return value

    @field_validator("mcp_allowed_servers")
    @classmethod
    def _mcp_allowlist_items_are_safe(cls, value: str) -> str:
        if any(not _ALLOWED_SERVER.fullmatch(item) for item in _split_allowlist(value)):
            msg = "MCP allowlist entries must be simple identifiers separated by commas"
            raise ValueError(msg)
        return value

    @field_validator("git_allowed_repositories")
    @classmethod
    def _git_allowlist_items_are_safe(cls, value: str) -> str:
        if any(not _ALLOWED_REPOSITORY.fullmatch(item) for item in _split_allowlist(value)):
            msg = "Git allowlist entries must be owner/repository names separated by commas"
            raise ValueError(msg)
        return value

    @field_validator("git_allowed_branches")
    @classmethod
    def _git_branch_allowlist_items_are_safe(cls, value: str) -> str:
        for item in _split_allowlist(value):
            if (
                ".." in item
                or "//" in item
                or item.endswith(("/", ".lock"))
                or not _ALLOWED_BRANCH_ENTRY.fullmatch(item)
            ):
                msg = (
                    "Git branch allowlist entries must be branch names or a prefix "
                    "ending in '/*', separated by commas"
                )
                raise ValueError(msg)
        return value

    @field_validator("llm_model")
    @classmethod
    def _model_name_is_not_blank(cls, value: str) -> str:
        if not value.strip():
            msg = "LLM_MODEL must not be blank"
            raise ValueError(msg)
        return value

    @field_validator("llm_base_url")
    @classmethod
    def _llm_base_url_is_safe(cls, value: str) -> str:
        parsed = urlparse(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            msg = "LLM_BASE_URL must be an http(s) URL without credentials, query or fragment"
            raise ValueError(msg)
        return value.rstrip("/")

    @field_validator("object_storage_root", "artifact_source_root")
    @classmethod
    def _storage_paths_are_usable(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            msg = "storage roots must be non-empty paths"
            raise ValueError(msg)
        return value

    @field_validator("runbook_root", "repository_workspace_root")
    @classmethod
    def _tool_roots_are_usable(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            msg = "tool roots must be non-empty paths"
            raise ValueError(msg)
        return value

    @field_validator("sandbox_root")
    @classmethod
    def _sandbox_root_is_usable(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            msg = "SANDBOX_ROOT must be a non-empty path"
            raise ValueError(msg)
        return value

    @field_validator("patch_allowed_paths")
    @classmethod
    def _patch_allowlist_items_are_safe(cls, value: str) -> str:
        for item in _split_allowlist(value):
            if (
                ".." in item
                or "\\" in item
                or item.startswith("/")
                or not _ALLOWED_PATCH_PATH_ENTRY.fullmatch(item)
            ):
                msg = (
                    "PATCH_ALLOWED_PATHS entries must be repository-relative paths "
                    "or prefixes ending in '/*', separated by commas"
                )
                raise ValueError(msg)
        return value

    @field_validator("validation_suites")
    @classmethod
    def _validation_suites_are_safe(cls, value: str) -> str:
        if not value.strip():
            return value
        try:
            parse_validation_suites(value)
        except ValueError as exc:
            msg = f"VALIDATION_SUITES is invalid: {exc}"
            raise ValueError(msg) from exc
        return value

    @field_validator("validation_runner_image_digest")
    @classmethod
    def _runner_digest_is_safe(cls, value: str) -> str:
        if "\x00" in value or "\n" in value or "\r" in value:
            msg = "VALIDATION_RUNNER_IMAGE_DIGEST must be a single printable value"
            raise ValueError(msg)
        return value.strip()

    @field_validator("pr_base_branch", "pr_head_branch_prefix")
    @classmethod
    def _pr_branches_are_safe(cls, value: str) -> str:
        if (
            not value
            or ".." in value
            or "//" in value
            or "\\" in value
            or value.startswith(("/", "-"))
            or value.endswith(("/", ".lock"))
            or not _ALLOWED_BRANCH_ENTRY.fullmatch(value)
        ):
            msg = "PR branch names must be valid git branch references"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _enforce_security_invariants(self) -> Settings:
        if self.shadow_mode_enabled:
            if self.patch_creation_enabled:
                msg = "SHADOW_MODE_ENABLED forbids PATCH_CREATION_ENABLED"
                raise ValueError(msg)
            if self.pr_creation_enabled:
                msg = "SHADOW_MODE_ENABLED forbids PR_CREATION_ENABLED"
                raise ValueError(msg)
            if self.human_decisions_enabled:
                msg = "SHADOW_MODE_ENABLED forbids HUMAN_DECISIONS_ENABLED"
                raise ValueError(msg)
            if self.validation_enabled:
                msg = "SHADOW_MODE_ENABLED forbids VALIDATION_ENABLED"
                raise ValueError(msg)

        if self.pr_creation_enabled and not self.patch_creation_enabled:
            msg = "PR_CREATION_ENABLED requires PATCH_CREATION_ENABLED"
            raise ValueError(msg)

        if self.pr_creation_enabled and not self.validation_enabled:
            msg = "PR_CREATION_ENABLED requires VALIDATION_ENABLED"
            raise ValueError(msg)

        if self.git_provider != "mock":
            if not self.git_api_token.get_secret_value():
                msg = "GIT_API_TOKEN is required when GIT_PROVIDER is github or gitlab"
                raise ValueError(msg)
            if (
                self.app_env not in {AppEnvironment.LOCAL, AppEnvironment.TEST}
                and urlparse(self.git_api_base).scheme != "https"
            ):
                msg = "GIT_API_BASE_URL must use https outside local/test environments"
                raise ValueError(msg)

        if self.validation_enabled:
            suite_set = self.validation_suite_set
            if suite_set is None:
                msg = "VALIDATION_ENABLED requires a non-empty VALIDATION_SUITES plan"
                raise ValueError(msg)
            missing = suite_set.missing_mandatory_gates
            if missing:
                names = ", ".join(sorted(gate.value for gate in missing))
                msg = (
                    "VALIDATION_SUITES must include a mandatory suite for each required gate: "
                    f"{names}"
                )
                raise ValueError(msg)
            if not self.repository_workspace_root.strip():
                msg = "VALIDATION_ENABLED requires REPOSITORY_WORKSPACE_ROOT"
                raise ValueError(msg)

        if self.human_decisions_enabled and not self.human_decision_token.get_secret_value():
            msg = "HUMAN_DECISIONS_ENABLED requires HUMAN_DECISION_TOKEN"
            raise ValueError(msg)

        if self.patch_creation_enabled and not self.patch_allowed_path_list:
            msg = "PATCH_CREATION_ENABLED requires a non-empty PATCH_ALLOWED_PATHS allowlist"
            raise ValueError(msg)

        if self.mcp_enabled and not self.mcp_allowed_server_names:
            msg = "MCP_ENABLED requires a non-empty MCP_ALLOWED_SERVERS allowlist"
            raise ValueError(msg)

        if self.pr_creation_enabled and not self.git_allowed_repositories_list:
            msg = "PR_CREATION_ENABLED requires a non-empty GIT_ALLOWED_REPOSITORIES allowlist"
            raise ValueError(msg)

        if self.otel_traces_exporter == "otlp" and not self.otel_exporter_otlp_endpoint:
            msg = "OTEL_TRACES_EXPORTER=otlp requires OTEL_EXPORTER_OTLP_ENDPOINT"
            raise ValueError(msg)

        if (
            self.otel_traces_exporter == "otlp"
            and self.app_env not in {AppEnvironment.LOCAL, AppEnvironment.TEST}
            and urlparse(self.otel_exporter_otlp_endpoint).scheme != "https"
        ):
            msg = "OTEL_EXPORTER_OTLP_ENDPOINT must use https outside local/test environments"
            raise ValueError(msg)

        if self.app_env not in {AppEnvironment.LOCAL, AppEnvironment.TEST}:
            if not self.observability_enabled:
                msg = "OBSERVABILITY_ENABLED must be true outside local/test environments"
                raise ValueError(msg)
            if not self.metrics_enabled:
                msg = "METRICS_ENABLED must be true outside local/test environments"
                raise ValueError(msg)
            if self.app_env is AppEnvironment.PRODUCTION and self.otel_traces_exporter != "otlp":
                msg = (
                    "OTEL_TRACES_EXPORTER=otlp is required in production so traces are "
                    "not silently dropped"
                )
                raise ValueError(msg)

        if self.worker_metrics_enabled and not (
            self.observability_enabled and self.metrics_enabled
        ):
            msg = "WORKER_METRICS_ENABLED requires OBSERVABILITY_ENABLED and METRICS_ENABLED"
            raise ValueError(msg)

        if self.worker_metrics_enabled and not self.worker_metrics_host.strip():
            msg = "WORKER_METRICS_HOST must not be blank"
            raise ValueError(msg)

        if self.audit_export_enabled:
            if not self.audit_export_endpoint:
                msg = "AUDIT_EXPORT_ENABLED requires AUDIT_EXPORT_ENDPOINT"
                raise ValueError(msg)
            if not self.audit_export_signing_key.get_secret_value():
                msg = "AUDIT_EXPORT_ENABLED requires AUDIT_EXPORT_SIGNING_KEY"
                raise ValueError(msg)
            if (
                self.app_env in {AppEnvironment.STAGING, AppEnvironment.PRODUCTION}
                and urlparse(self.audit_export_endpoint).scheme != "https"
            ):
                msg = "AUDIT_EXPORT_ENDPOINT must use https outside local/test environments"
                raise ValueError(msg)
            signing_key = self.audit_export_signing_key.get_secret_value()
            if signing_key in {
                self.api_auth_token.get_secret_value(),
                self.human_decision_token.get_secret_value(),
                self.ci_webhook_secret.get_secret_value(),
            }:
                msg = "AUDIT_EXPORT_SIGNING_KEY must be distinct from other credentials"
                raise ValueError(msg)

        if self.queue_backend != "local":
            msg = (
                "only the local PostgreSQL outbox queue backend is implemented in this phase; "
                "set QUEUE_BACKEND=local until an external adapter is reviewed"
            )
            raise ValueError(msg)

        if self.object_storage_backend == "s3":
            if not self.s3_endpoint_url:
                msg = "OBJECT_STORAGE_BACKEND=s3 requires S3_ENDPOINT_URL"
                raise ValueError(msg)
            if not self.s3_bucket:
                msg = "OBJECT_STORAGE_BACKEND=s3 requires S3_BUCKET"
                raise ValueError(msg)
            if not self.s3_access_key_id.get_secret_value() or not (
                self.s3_secret_access_key.get_secret_value()
            ):
                msg = "OBJECT_STORAGE_BACKEND=s3 requires S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY"
                raise ValueError(msg)
            if (
                self.app_env not in {AppEnvironment.LOCAL, AppEnvironment.TEST}
                and urlparse(self.s3_endpoint_url).scheme != "https"
            ):
                msg = "S3_ENDPOINT_URL must use https outside local/test environments"
                raise ValueError(msg)

        if self.llm_provider == "azure_openai":
            msg = (
                "only the OpenAI-compatible provider adapter is implemented in this phase; "
                "set LLM_PROVIDER=openai or mock until an Azure adapter is reviewed"
            )
            raise ValueError(msg)

        if self.llm_provider == "openai" and not self.llm_api_key.get_secret_value():
            msg = "LLM_API_KEY is required when LLM_PROVIDER=openai"
            raise ValueError(msg)

        if (
            self.app_env in {AppEnvironment.STAGING, AppEnvironment.PRODUCTION}
            and self.llm_provider == "openai"
            and urlparse(self.llm_base_url).scheme != "https"
        ):
            msg = "LLM_BASE_URL must use https outside local/test environments"
            raise ValueError(msg)

        if self.max_evidence_bytes_per_execution < self.max_evidence_bytes:
            msg = "MAX_EVIDENCE_BYTES_PER_EXECUTION must be at least MAX_EVIDENCE_BYTES"
            raise ValueError(msg)

        if self.llm_max_evidence_chars_total > self.llm_max_prompt_chars:
            msg = "LLM_MAX_EVIDENCE_CHARS_TOTAL must not exceed LLM_MAX_PROMPT_CHARS"
            raise ValueError(msg)

        if self.app_env in {AppEnvironment.STAGING, AppEnvironment.PRODUCTION} and not (
            self.redaction_enabled
        ):
            msg = "REDACTION_ENABLED must be true outside local/test environments"
            raise ValueError(msg)

        if self.app_env in {AppEnvironment.STAGING, AppEnvironment.PRODUCTION}:
            if not self.ci_webhook_secret.get_secret_value():
                msg = "CI_WEBHOOK_SECRET is required outside local/test environments"
                raise ValueError(msg)
            if not self.git_allowed_repositories_list:
                msg = "GIT_ALLOWED_REPOSITORIES must be non-empty outside local/test environments"
                raise ValueError(msg)
            if not self.git_allowed_branches_list:
                msg = "GIT_ALLOWED_BRANCHES must be non-empty outside local/test environments"
                raise ValueError(msg)
            if not self.api_auth_token.get_secret_value():
                msg = "API_AUTH_TOKEN is required outside local/test environments"
                raise ValueError(msg)
            evidence_token = self.api_evidence_read_token.get_secret_value()
            if not evidence_token:
                msg = (
                    "API_EVIDENCE_READ_TOKEN is required outside local/test environments "
                    "to enforce the evidence-reader role"
                )
                raise ValueError(msg)
            if evidence_token == self.api_auth_token.get_secret_value():
                msg = "API_EVIDENCE_READ_TOKEN must be separate from API_AUTH_TOKEN"
                raise ValueError(msg)
            if self.validation_enabled and not self.validation_runner_image_digest:
                msg = "VALIDATION_RUNNER_IMAGE_DIGEST is required outside local/test environments"
                raise ValueError(msg)
            human_token = self.human_decision_token.get_secret_value()
            if (
                self.human_decisions_enabled
                and human_token == self.api_auth_token.get_secret_value()
            ):
                msg = "HUMAN_DECISION_TOKEN must be separate from API_AUTH_TOKEN"
                raise ValueError(msg)
            if self.human_decisions_enabled:
                assertion_secret = self.human_assertion_secret.get_secret_value()
                if not assertion_secret:
                    msg = (
                        "HUMAN_ASSERTION_SECRET is required when human decisions are "
                        "enabled outside local/test environments"
                    )
                    raise ValueError(msg)
                if assertion_secret in {
                    human_token,
                    self.api_auth_token.get_secret_value(),
                    self.api_evidence_read_token.get_secret_value(),
                }:
                    msg = "HUMAN_ASSERTION_SECRET must be distinct from other credentials"
                    raise ValueError(msg)
                if not self.human_allowed_origin_list:
                    msg = (
                        "HUMAN_ALLOWED_ORIGINS is required when human decisions are "
                        "enabled outside local/test environments"
                    )
                    raise ValueError(msg)

        if self.app_env is AppEnvironment.PRODUCTION:
            if self.llm_provider == "mock":
                msg = "mock LLM provider is not permitted in production"
                raise ValueError(msg)
            if self.git_provider == "mock":
                msg = "mock git provider is not permitted in production"
                raise ValueError(msg)
            if self.llm_model == "approved-model-name":
                msg = "LLM_MODEL must name an approved production model"
                raise ValueError(msg)

        return self

    @property
    def webhook_configured(self) -> bool:
        """Whether webhook authentication can be performed at all."""

        return bool(self.ci_webhook_secret.get_secret_value())

    @property
    def mcp_allowed_server_names(self) -> tuple[str, ...]:
        return _split_allowlist(self.mcp_allowed_servers)

    @property
    def git_allowed_repositories_list(self) -> tuple[str, ...]:
        return _split_allowlist(self.git_allowed_repositories)

    @property
    def git_allowed_branches_list(self) -> tuple[str, ...]:
        return _split_allowlist(self.git_allowed_branches)

    @property
    def patch_allowed_path_list(self) -> tuple[str, ...]:
        return _split_allowlist(self.patch_allowed_paths)

    @property
    def human_allowed_origin_list(self) -> tuple[str, ...]:
        return _split_allowlist(self.human_allowed_origins)

    @property
    def git_api_base(self) -> str:
        """Return the provider API base URL, defaulting to the public service."""

        if self.git_api_base_url:
            return self.git_api_base_url
        if self.git_provider == "github":
            return "https://api.github.com"
        if self.git_provider == "gitlab":
            return "https://gitlab.com/api/v4"
        return ""

    @property
    def validation_suite_set(self) -> ValidationSuiteSet | None:
        """Return the reviewed suite plan, or ``None`` when none is configured."""

        if not self.validation_suites.strip():
            return None
        return parse_validation_suites(self.validation_suites)

    @property
    def json_logs(self) -> bool:
        """JSON logs everywhere except human-facing local development."""

        return self.app_env not in {AppEnvironment.LOCAL, AppEnvironment.TEST}

    @property
    def api_docs_enabled(self) -> bool:
        """Interactive docs are disabled outside local/test."""

        return self.app_env in {AppEnvironment.LOCAL, AppEnvironment.TEST}

    @property
    def is_production(self) -> bool:
        return self.app_env is AppEnvironment.PRODUCTION


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings singleton.

    Tests and tooling may call ``get_settings.cache_clear()`` when changing
    environment variables.
    """

    return Settings()
