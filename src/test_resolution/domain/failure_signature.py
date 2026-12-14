"""Stable failure signatures for historical comparison.

A signature is a SHA-256 digest over normalized, stable attributes. Dynamic
timestamps, UUIDs, long hex identifiers and long numbers are replaced so that
the same underlying failure produces the same digest across runs. Raw error
messages are never stored in the signature, only the digest and safe metadata.
"""

from __future__ import annotations

import hashlib
import json
import re

from pydantic import BaseModel, ConfigDict, Field

from test_resolution.domain.evidence import FailureObservation

_NORMALIZERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
            r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
        ),
        "<uuid>",
    ),
    (
        re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"),
        "<timestamp>",
    ),
    (re.compile(r"\b(?:19|20)\d{2}-\d{2}-\d{2}\b"), "<date>"),
    (re.compile(r"\b0x[0-9a-fA-F]+\b"), "<hex>"),
    (re.compile(r"\b[0-9a-fA-F]{16,}\b"), "<hex>"),
    (re.compile(r"(?<!\d)\d{6,}(?!\d)"), "<number>"),
)

_LOCATOR = re.compile(
    r"(?:locator|getByRole|getByTestId|getByText|getByLabel|getByPlaceholder)"
    r"\([^)\n]{0,200}\)",
    re.IGNORECASE,
)
_STACK_FRAME = re.compile(r"at\s+(?:async\s+)?([A-Za-z0-9_.$<>]+)\s+\(([^()\s]+):(\d+):(\d+)\)")
_ERROR_TYPE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_.]{0,63}(?:Error|Exception))\s*:")


class FailureSignature(BaseModel):
    """Digest and safe, stable attributes used to match prior failures."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    test_id: str = Field(min_length=1, max_length=512)
    error_type: str = Field(min_length=1, max_length=128)
    project: str = Field(min_length=1, max_length=64)
    normalized_message: str = Field(min_length=1, max_length=500)
    locator: str | None = Field(default=None, max_length=200)
    stack_frame: str | None = Field(default=None, max_length=300)


def normalize_error_message(message: str) -> str:
    """Collapse dynamic values and whitespace, without keeping PII."""

    normalized = " ".join(message.split())
    for pattern, replacement in _NORMALIZERS:
        normalized = pattern.sub(replacement, normalized)
    normalized = normalized.strip().lower()
    return normalized[:500] or "unknown failure"


def extract_locator(message: str) -> str | None:
    match = _LOCATOR.search(message)
    if match is None:
        return None
    return " ".join(match.group(0).split())[:200]


def extract_stack_frame(stack: str | None) -> str | None:
    if not stack:
        return None
    match = _STACK_FRAME.search(stack)
    if match is None:
        return None
    function, file_path = match.group(1), match.group(2)
    basename = file_path.replace("\\", "/").rsplit("/", 1)[-1]
    return f"at {function} ({basename})"[:300]


def extract_error_type(message: str, *, fallback: str = "Error") -> str:
    match = _ERROR_TYPE.match(message)
    if match is None:
        return fallback
    return match.group(1)[:128]


def generate_failure_signature(observation: FailureObservation) -> FailureSignature:
    """Build a deterministic signature from one failure observation."""

    normalized_message = normalize_error_message(observation.error_message)
    locator = extract_locator(observation.error_message)
    stack_frame = extract_stack_frame(observation.stack)
    canonical = {
        "test_id": observation.test_id.strip().lower()[:512],
        "error_type": observation.error_type.strip().lower()[:128],
        "normalized_message": normalized_message,
        "locator": locator.lower() if locator else None,
        "stack_frame": stack_frame.lower() if stack_frame else None,
        "project": observation.project.strip().lower()[:64],
    }
    digest = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return FailureSignature(
        digest=digest,
        test_id=observation.test_id[:512],
        error_type=observation.error_type[:128] or "Error",
        project=observation.project[:64] or "unknown",
        normalized_message=normalized_message,
        locator=locator,
        stack_frame=stack_frame,
    )
