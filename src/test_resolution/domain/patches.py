"""Patch plan and unified-diff value objects.

A patch is never an instruction to run a command. It is a structured plan plus a
strictly parsed, bounded unified diff. Every value object here is immutable and
rejects unknown fields so downstream services can rely on the exact shape.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from test_resolution.domain.enums import RiskLevel

_MAX_PATH_CHARS = 512
_PATH_SEGMENT = re.compile(r"^[A-Za-z0-9._-]+$")


def normalize_repository_path(raw_path: str) -> str:
    """Return a safe, normalized repository-relative POSIX path.

    The function is deliberately strict: absolute paths, drive letters,
    backslashes, NUL bytes, empty segments, ``.``/``..`` segments and the
    reserved ``.git`` tree are rejected. Path safety must not depend on the
    operating system's interpretation of the string.
    """

    if not raw_path or len(raw_path) > _MAX_PATH_CHARS:
        msg = "repository path is empty or too long"
        raise ValueError(msg)
    if "\x00" in raw_path or "\\" in raw_path:
        msg = "repository path contains a forbidden character"
        raise ValueError(msg)
    if raw_path.startswith("/") or raw_path.endswith("/"):
        msg = "repository path must be relative and must not end with a slash"
        raise ValueError(msg)
    if ":" in raw_path:
        msg = "repository path must not contain a drive or scheme separator"
        raise ValueError(msg)

    segments = raw_path.split("/")
    if any(segment in {"", ".", ".."} for segment in segments):
        msg = "repository path contains an empty, current or parent segment"
        raise ValueError(msg)
    if any(not _PATH_SEGMENT.fullmatch(segment) for segment in segments):
        msg = "repository path contains an unsupported character"
        raise ValueError(msg)
    if segments[0] == ".git":
        msg = "the .git tree is never patchable"
        raise ValueError(msg)
    return "/".join(segments)


class PatchModel(BaseModel):
    """Strict base model for patch plans."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


class PatchPlanProposal(PatchModel):
    """Untrusted structured plan submitted by the model or an operator.

    The server never trusts the declared risk or the file list beyond validation:
    it computes the effective risk from deterministic policy and rejects any diff
    hunk outside ``files_allowed_to_change``.
    """

    files_allowed_to_change: tuple[str, ...] = Field(min_length=1, max_length=20)
    intended_behavior: str = Field(min_length=1, max_length=2_000)
    evidence_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=20)
    required_tests: tuple[str, ...] = Field(min_length=1, max_length=20)
    prohibited_changes: tuple[str, ...] = Field(default_factory=tuple, max_length=20)
    declared_risk_level: RiskLevel = RiskLevel.MEDIUM

    @field_validator("files_allowed_to_change")
    @classmethod
    def _paths_are_safe(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(normalize_repository_path(path) for path in value)
        if len(set(normalized)) != len(normalized):
            msg = "files_allowed_to_change contains duplicate paths"
            raise ValueError(msg)
        return normalized

    @field_validator("evidence_ids", "required_tests", "prohibited_changes")
    @classmethod
    def _items_are_not_blank(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in value):
            msg = "patch plan items must not be blank"
            raise ValueError(msg)
        return value


class PatchPlan(PatchModel):
    """Effective, server-assigned plan persisted with a patch."""

    files_allowed_to_change: tuple[str, ...] = Field(min_length=1, max_length=20)
    intended_behavior: str = Field(min_length=1, max_length=2_000)
    evidence_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=20)
    required_tests: tuple[str, ...] = Field(min_length=1, max_length=20)
    prohibited_changes: tuple[str, ...] = Field(default_factory=tuple, max_length=20)
    risk_level: RiskLevel
    human_review_required: bool = True

    @classmethod
    def from_proposal(
        cls,
        proposal: PatchPlanProposal,
        *,
        risk_level: RiskLevel,
    ) -> PatchPlan:
        """Build the effective plan, always requiring human review."""

        return cls(
            files_allowed_to_change=proposal.files_allowed_to_change,
            intended_behavior=proposal.intended_behavior,
            evidence_ids=proposal.evidence_ids,
            required_tests=proposal.required_tests,
            prohibited_changes=proposal.prohibited_changes,
            risk_level=risk_level,
            human_review_required=True,
        )


RISK_ORDER: tuple[RiskLevel, ...] = (
    RiskLevel.LOW,
    RiskLevel.MEDIUM,
    RiskLevel.HIGH,
    RiskLevel.CRITICAL,
)


def higher_risk(first: RiskLevel, second: RiskLevel) -> RiskLevel:
    """Return the more severe of two risk levels."""

    return first if RISK_ORDER.index(first) >= RISK_ORDER.index(second) else second


class ChangeKind(StrEnum):
    ADD = "add"
    MODIFY = "modify"
    DELETE = "delete"


@dataclass(frozen=True, slots=True)
class DiffLine:
    """One line in a hunk. ``kind`` is a single space, ``+`` or ``-``."""

    kind: str
    text: str


@dataclass(frozen=True, slots=True)
class DiffHunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: tuple[DiffLine, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class FileDiff:
    """All hunks for exactly one repository path."""

    path: str
    change_kind: ChangeKind
    hunks: tuple[DiffHunk, ...]
    no_newline: bool = False

    @property
    def lines_added(self) -> int:
        return sum(1 for hunk in self.hunks for line in hunk.lines if line.kind == "+")

    @property
    def lines_removed(self) -> int:
        return sum(1 for hunk in self.hunks for line in hunk.lines if line.kind == "-")

    @property
    def added_lines(self) -> tuple[str, ...]:
        return tuple(line.text for hunk in self.hunks for line in hunk.lines if line.kind == "+")

    @property
    def removed_lines(self) -> tuple[str, ...]:
        return tuple(line.text for hunk in self.hunks for line in hunk.lines if line.kind == "-")


@dataclass(frozen=True, slots=True)
class ParsedDiff:
    """Bounded, structurally validated unified diff."""

    files: tuple[FileDiff, ...]

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(file.path for file in self.files)

    @property
    def lines_added(self) -> int:
        return sum(file.lines_added for file in self.files)

    @property
    def lines_removed(self) -> int:
        return sum(file.lines_removed for file in self.files)


@dataclass(frozen=True, slots=True)
class DiffLimits:
    """Hard bounds applied before any file is read or written."""

    max_bytes: int = 1_048_576
    max_files: int = 50
    max_lines: int = 5_000
