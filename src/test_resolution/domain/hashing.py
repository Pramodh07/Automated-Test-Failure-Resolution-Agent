"""Canonical hashing helpers shared by events, audit records and queue keys.

Canonical JSON (sorted keys, compact separators, UTF-8) makes hashes stable
across processes and languages, which is required for tamper detection and
idempotency comparisons.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_json(value: Any) -> str:
    """Return a deterministic JSON encoding of ``value``."""

    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def sha256_hex(value: str | bytes) -> str:
    """Return the lowercase SHA-256 hex digest of a string or byte payload."""

    data = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def hash_payload(value: Any) -> str:
    """Hash a JSON-compatible payload using canonical encoding."""

    return sha256_hex(canonical_json(value))
