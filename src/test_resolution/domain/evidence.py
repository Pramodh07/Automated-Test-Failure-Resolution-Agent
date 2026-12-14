"""Evidence policy: sizes, MIME types, references, storage keys and expiry.

Evidence is untrusted input. Every artifact passes through these pure checks
before bytes reach object storage, and callers never supply URLs or paths.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from test_resolution.domain.enums import EvidenceKind
from test_resolution.domain.errors import (
    ArtifactTooLargeError,
    EmptyArtifactError,
    InvalidArtifactReferenceError,
    UnsupportedArtifactTypeError,
)
from test_resolution.domain.events import ArtifactReferences

_REFERENCE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")
_STORAGE_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,510}$")

TEXT_KINDS: frozenset[EvidenceKind] = frozenset(
    {
        EvidenceKind.PLAYWRIGHT_REPORT,
        EvidenceKind.CONSOLE_LOG,
        EvidenceKind.NETWORK_LOG,
        EvidenceKind.APPLICATION_LOG,
        EvidenceKind.COMMIT_DIFF,
        EvidenceKind.SOURCE_FILE,
        EvidenceKind.TEST_FILE,
        EvidenceKind.RUNBOOK,
        EvidenceKind.OTHER,
    }
)

_BINARY_SIGNATURES: dict[EvidenceKind, tuple[tuple[bytes, str], ...]] = {
    EvidenceKind.TRACE: (
        (b"PK\x03\x04", "application/zip"),
        (b"PK\x05\x06", "application/zip"),
        (b"PK\x07\x08", "application/zip"),
    ),
    EvidenceKind.SCREENSHOT: (
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"\xff\xd8\xff", "image/jpeg"),
        (b"RIFF", "image/webp"),
    ),
}

_MAX_JSON_DEPTH = 64


@dataclass(frozen=True, slots=True)
class FailureObservation:
    """One failing test extracted from a report or the normalized event."""

    test_id: str
    file: str
    project: str
    retry: int
    error_type: str
    error_message: str
    stack: str | None = None


def validate_artifact_reference(reference: str) -> str:
    """Return a safe opaque artifact reference or raise."""

    if (
        not _REFERENCE.fullmatch(reference)
        or ".." in reference
        or "://" in reference
        or reference.startswith(("/", "\\"))
        or "\\" in reference
    ):
        msg = "artifact reference must be an opaque identifier"
        raise InvalidArtifactReferenceError(msg)
    return reference


def artifact_reference_items(
    references: ArtifactReferences,
) -> tuple[tuple[EvidenceKind, str], ...]:
    """Return present references in a deterministic collection order."""

    mapping: tuple[tuple[EvidenceKind, str | None], ...] = (
        (EvidenceKind.PLAYWRIGHT_REPORT, references.playwright_report),
        (EvidenceKind.TRACE, references.trace),
        (EvidenceKind.SCREENSHOT, references.screenshot),
        (EvidenceKind.CONSOLE_LOG, references.console_log),
        (EvidenceKind.NETWORK_LOG, references.network_log),
    )
    return tuple((kind, reference) for kind, reference in mapping if reference is not None)


def is_text_kind(kind: EvidenceKind) -> bool:
    return kind in TEXT_KINDS


def ensure_artifact_size(*, kind: EvidenceKind, size: int, max_bytes: int) -> None:
    """Reject empty or oversized artifacts before reading or storing them."""

    if size <= 0:
        msg = f"{kind.value} artifact is empty"
        raise EmptyArtifactError(msg)
    if size > max_bytes:
        msg = f"{kind.value} artifact exceeds the {max_bytes}-byte limit"
        raise ArtifactTooLargeError(msg)


def ensure_total_size(*, current_bytes: int, new_bytes: int, max_bytes: int) -> None:
    if current_bytes + new_bytes > max_bytes:
        msg = f"evidence for this execution exceeds the {max_bytes}-byte limit"
        raise ArtifactTooLargeError(msg, code="execution_size_limit")


def detect_mime_type(*, kind: EvidenceKind, data: bytes) -> str:
    """Detect and allow-list the artifact type from its bytes, not a header."""

    if kind in _BINARY_SIGNATURES:
        for signature, mime_type in _BINARY_SIGNATURES[kind]:
            if data.startswith(signature):
                if mime_type == "image/webp" and data[8:12] != b"WEBP":
                    continue
                return mime_type
        msg = f"{kind.value} artifact does not match an allowed binary type"
        raise UnsupportedArtifactTypeError(msg)

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        msg = f"{kind.value} artifact is not valid UTF-8 text"
        raise UnsupportedArtifactTypeError(msg) from exc
    if "\x00" in text:
        msg = f"{kind.value} artifact contains NUL bytes"
        raise UnsupportedArtifactTypeError(msg)

    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            json.loads(text)
        except (json.JSONDecodeError, RecursionError):
            if kind is EvidenceKind.PLAYWRIGHT_REPORT:
                msg = "playwright report is not valid JSON"
                raise UnsupportedArtifactTypeError(msg) from None
            return "text/plain"
        return "application/json"

    if kind is EvidenceKind.PLAYWRIGHT_REPORT:
        msg = "playwright report must be a JSON object"
        raise UnsupportedArtifactTypeError(msg)
    return "text/plain"


def ensure_json_depth(value: Any, *, max_depth: int = _MAX_JSON_DEPTH) -> None:
    """Reject pathologically nested JSON before schema validation."""

    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            msg = f"JSON nesting exceeds the {max_depth}-level limit"
            raise UnsupportedArtifactTypeError(msg)
        if isinstance(current, dict):
            stack.extend((item, depth + 1) for item in current.values())
        elif isinstance(current, list):
            stack.extend((item, depth + 1) for item in current)


def storage_key_for(
    *,
    execution_id: UUID,
    kind: EvidenceKind,
    content_hash: str,
) -> str:
    """Build a deterministic, content-addressed object key.

    Deterministic keys make artifact creation idempotent: replaying the same
    redacted content writes the same object instead of a duplicate.
    """

    if not re.fullmatch(r"[0-9a-f]{64}", content_hash):
        msg = "content hash must be a lowercase SHA-256 hex digest"
        raise ValueError(msg)
    key = f"executions/{execution_id}/evidence/{kind.value}/{content_hash}"
    if not _STORAGE_KEY.fullmatch(key) or ".." in key.split("/"):
        msg = "generated storage key is not safe"
        raise ValueError(msg)
    return key


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def expires_at(*, now: datetime, retention_days: int) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        msg = "expiry calculation requires a timezone-aware timestamp"
        raise ValueError(msg)
    if retention_days < 1:
        msg = "retention days must be positive"
        raise ValueError(msg)
    return now + timedelta(days=retention_days)


def utcnow() -> datetime:
    return datetime.now(UTC)
