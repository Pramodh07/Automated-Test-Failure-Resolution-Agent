"""Typed CI failure-event contract (schema version ``1.0``).

The event is the only untrusted input crossing the ingestion boundary. It is
validated strictly before persistence and is never allowed to carry artifact
URLs: callers supply opaque references that are resolved through authenticated
storage adapters.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)

SCHEMA_VERSION = "1.0"

_OPAQUE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"
_REPOSITORY_PATTERN = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"
_COMMIT_SHA_PATTERN = r"^[0-9a-f]{7,64}$"
_ENVIRONMENT_PATTERN = r"^[A-Za-z0-9._-]{1,64}$"
_BRANCH_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,254}$"


def _reject_traversal(value: str) -> str:
    if "://" in value or value.startswith(("/", "\\")) or ".." in value:
        msg = "value must be an opaque identifier, not a path or URL"
        raise ValueError(msg)
    return value


def _validate_relative_test_path(value: str) -> str:
    if "://" in value or value.startswith(("/", "\\")):
        msg = "test file must be a repository-relative path"
        raise ValueError(msg)
    if ".." in value.split("/") or "\\" in value or "\x00" in value:
        msg = "test file must not contain traversal, backslashes or NUL bytes"
        raise ValueError(msg)
    return value


def _validate_branch(value: str) -> str:
    if ".." in value or "//" in value or "\\" in value or value.endswith(("/", ".lock")):
        msg = "branch must be a valid git branch reference"
        raise ValueError(msg)
    return value


def _require_timezone(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        msg = "timestamp must be timezone-aware"
        raise ValueError(msg)
    return value


OpaqueArtifactId = Annotated[
    str,
    StringConstraints(pattern=_OPAQUE_ID_PATTERN, min_length=1, max_length=256),
    AfterValidator(_reject_traversal),
]


class CiProvider(StrEnum):
    GITHUB_ACTIONS = "github_actions"
    GITLAB_CI = "gitlab_ci"
    JENKINS = "jenkins"


class FailedTest(BaseModel):
    """One failed test case from a CI run."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    test_id: str = Field(min_length=1, max_length=512)
    file: str = Field(min_length=1, max_length=1024)
    project: str = Field(min_length=1, max_length=64)
    retry: int = Field(ge=0, le=100)
    error_type: str = Field(min_length=1, max_length=128)
    error_summary: str = Field(min_length=1, max_length=2000)

    @field_validator("file")
    @classmethod
    def _file_is_relative(cls, value: str) -> str:
        return _validate_relative_test_path(value)


class ArtifactReferences(BaseModel):
    """Opaque artifact identifiers resolved by the evidence storage adapter.

    Arbitrary URLs, absolute paths and traversal segments are rejected. Artifacts
    may legitimately be missing, so every field is optional.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    playwright_report: OpaqueArtifactId | None = None
    trace: OpaqueArtifactId | None = None
    screenshot: OpaqueArtifactId | None = None
    console_log: OpaqueArtifactId | None = None
    network_log: OpaqueArtifactId | None = None


class FailureEvent(BaseModel):
    """Normalized CI failure event, schema version ``1.0``."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    event_id: str = Field(
        pattern=(
            r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
            r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
        )
    )
    schema_version: Literal["1.0"]
    provider: CiProvider
    repository: str = Field(min_length=3, max_length=255, pattern=_REPOSITORY_PATTERN)
    commit_sha: str = Field(min_length=7, max_length=64, pattern=_COMMIT_SHA_PATTERN)
    branch: str = Field(min_length=1, max_length=255, pattern=_BRANCH_PATTERN)
    run_id: str = Field(min_length=1, max_length=255)
    job_id: str = Field(min_length=1, max_length=255)
    environment: str = Field(min_length=1, max_length=64, pattern=_ENVIRONMENT_PATTERN)
    test_framework: Literal["playwright"] = "playwright"
    test_run_timestamp: datetime
    failed_tests: list[FailedTest] = Field(min_length=1, max_length=500)
    artifact_references: ArtifactReferences = Field(default_factory=ArtifactReferences)

    @field_validator("branch")
    @classmethod
    def _branch_is_valid(cls, value: str) -> str:
        return _validate_branch(value)

    @field_validator("test_run_timestamp")
    @classmethod
    def _timestamp_is_timezone_aware(cls, value: datetime) -> datetime:
        return _require_timezone(value)

    @field_validator("repository")
    @classmethod
    def _repository_has_no_traversal(cls, value: str) -> str:
        if ".." in value:
            msg = "repository must not contain traversal segments"
            raise ValueError(msg)
        return value

    @property
    def idempotency_key(self) -> str:
        """Stable deduplication key for ingestion."""

        return f"failure-event:{self.event_id}"
