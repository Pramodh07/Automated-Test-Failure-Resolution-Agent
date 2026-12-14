"""Signed human reviewer assertions for the decision endpoint.

The decision endpoint sits behind an authenticating proxy. The proxy proves the
reviewer's identity to the organization's identity provider and then forwards a
short-lived, audience-bound assertion. The agent never accepts a bare header in
staging or production: it verifies an HMAC-signed assertion, its issuer,
audience, age, subject and role.

The assertion is intentionally not a general-purpose JWT implementation. It has
exactly one algorithm (HS256), no ``none`` option, no key discovery and no
nested claims. The signing secret is shared only with the authenticating proxy.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from test_resolution.domain.decisions import validate_actor_id


class ReviewerAssertionError(ValueError):
    """A reviewer assertion is missing, malformed, expired or unauthorized."""


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + padding)
    except (binascii.Error, ValueError) as exc:
        raise ReviewerAssertionError("reviewer assertion is not valid base64url") from exc


def _signature(secret: str, payload: bytes) -> str:
    return _b64encode(hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).digest())


@dataclass(frozen=True, slots=True)
class ReviewerAssertion:
    """The verified claims the agent relies on."""

    subject: str
    roles: tuple[str, ...]
    issuer: str
    audience: str
    issued_at: int
    expires_at: int
    assertion_id: str


def issue_assertion(
    *,
    secret: str,
    subject: str,
    roles: tuple[str, ...],
    issuer: str,
    audience: str,
    now: int | None = None,
    lifetime_seconds: int = 120,
    assertion_id: str | None = None,
) -> str:
    """Create an assertion. Used by tests and by proxy integration docs."""

    if not secret:
        msg = "a reviewer assertion secret is required"
        raise ReviewerAssertionError(msg)
    issued = int(time.time()) if now is None else now
    payload = {
        "sub": subject,
        "roles": list(roles),
        "iss": issuer,
        "aud": audience,
        "iat": issued,
        "exp": issued + lifetime_seconds,
        "jti": assertion_id or str(uuid4()),
    }
    encoded = _b64encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = _signature(secret, encoded.encode("ascii"))
    return f"{encoded}.{signature}"


def verify_assertion(
    token: str,
    *,
    secret: str,
    issuer: str,
    audience: str,
    required_role: str,
    max_age_seconds: int = 300,
    now: int | None = None,
) -> ReviewerAssertion:
    """Verify signature, freshness, audience, subject and role."""

    if not secret:
        raise ReviewerAssertionError("reviewer assertions are not configured")
    if token.count(".") != 1:
        raise ReviewerAssertionError("reviewer assertion must have exactly two parts")
    encoded, presented = token.split(".", 1)
    if not encoded or not presented:
        raise ReviewerAssertionError("reviewer assertion is incomplete")
    expected = _signature(secret, encoded.encode("ascii"))
    if not hmac.compare_digest(presented, expected):
        raise ReviewerAssertionError("reviewer assertion signature is invalid")
    try:
        claims: Any = json.loads(_b64decode(encoded))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ReviewerAssertionError("reviewer assertion claims are not valid JSON") from exc
    if not isinstance(claims, dict):
        raise ReviewerAssertionError("reviewer assertion claims must be an object")
    if claims.get("iss") != issuer:
        raise ReviewerAssertionError("reviewer assertion issuer is not trusted")
    if claims.get("aud") != audience:
        raise ReviewerAssertionError("reviewer assertion audience is not this service")
    subject = claims.get("sub")
    if not isinstance(subject, str):
        raise ReviewerAssertionError("reviewer assertion subject is missing")
    try:
        validate_actor_id(subject)
    except ValueError as exc:
        raise ReviewerAssertionError("reviewer assertion subject is not authorized") from exc
    roles = claims.get("roles")
    if (
        not isinstance(roles, list)
        or not all(isinstance(role, str) for role in roles)
        or required_role not in roles
    ):
        raise ReviewerAssertionError("reviewer assertion lacks the required role")
    issued_at = claims.get("iat")
    expires_at = claims.get("exp")
    if not isinstance(issued_at, int) or not isinstance(expires_at, int):
        raise ReviewerAssertionError("reviewer assertion timestamps are missing")
    current = int(time.time()) if now is None else now
    if expires_at <= current:
        raise ReviewerAssertionError("reviewer assertion has expired")
    if issued_at > current + 60:
        raise ReviewerAssertionError("reviewer assertion was issued in the future")
    if current - issued_at > max_age_seconds:
        raise ReviewerAssertionError("reviewer assertion is too old")
    if expires_at - issued_at > max_age_seconds + 60:
        raise ReviewerAssertionError("reviewer assertion lifetime exceeds the policy")
    assertion_id = claims.get("jti")
    if not isinstance(assertion_id, str) or not assertion_id:
        raise ReviewerAssertionError("reviewer assertion id is missing")
    return ReviewerAssertion(
        subject=subject,
        roles=tuple(roles),
        issuer=issuer,
        audience=audience,
        issued_at=issued_at,
        expires_at=expires_at,
        assertion_id=assertion_id,
    )


def assertion_expiry(assertion: ReviewerAssertion) -> datetime:
    """Return the expiry as an aware UTC timestamp for audit metadata."""

    return datetime.fromtimestamp(assertion.expires_at, tz=UTC)
