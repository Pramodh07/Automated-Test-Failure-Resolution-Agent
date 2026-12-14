"""Signed CI webhook verification.

CI sends ``X-CI-Timestamp`` (Unix seconds) and ``X-CI-Signature``
(``sha256=<hex>``) headers. The signature covers ``<timestamp>.<raw body>``, so
changing either the payload or the timestamp invalidates it. Timestamps outside
a configurable window are rejected, and replay beyond that window is neutralised
by event-id idempotency in the ingestion service.
"""

from __future__ import annotations

import hashlib
import hmac
import time

HEADER_TIMESTAMP = "X-CI-Timestamp"
HEADER_SIGNATURE = "X-CI-Signature"
SIGNATURE_PREFIX = "sha256="


class WebhookSignatureError(PermissionError):
    """Base class for any signature or replay protection failure."""


class WebhookNotConfiguredError(WebhookSignatureError):
    """The webhook secret is missing; every request must be rejected."""


class MissingSignatureError(WebhookSignatureError):
    """A required authentication header is absent."""


class InvalidSignatureError(WebhookSignatureError):
    """The signature header is malformed or does not match the payload."""


class StaleSignatureError(WebhookSignatureError):
    """The request timestamp is outside the accepted replay window."""


def compute_signature(*, secret: str | bytes, timestamp: str, body: bytes) -> str:
    """Return the canonical ``sha256=<hex>`` signature for a request."""

    key = secret.encode("utf-8") if isinstance(secret, str) else secret
    message = timestamp.encode("ascii") + b"." + body
    digest = hmac.new(key, message, hashlib.sha256).hexdigest()
    return f"{SIGNATURE_PREFIX}{digest}"


def verify_signature(
    *,
    secret: str,
    timestamp: str | None,
    signature: str | None,
    body: bytes,
    tolerance_seconds: int,
    now_epoch_seconds: int | None = None,
) -> None:
    """Validate a signed request or raise a :class:`WebhookSignatureError`.

    The caller maps every subclass to the same generic unauthorized response so
    that attackers cannot distinguish a stale timestamp from a bad signature.
    """

    if not secret:
        msg = "CI webhook signing is not configured"
        raise WebhookNotConfiguredError(msg)
    if timestamp is None or signature is None:
        msg = "missing webhook authentication headers"
        raise MissingSignatureError(msg)

    if not timestamp.isdigit() or len(timestamp) > 20:
        msg = "malformed webhook timestamp"
        raise InvalidSignatureError(msg)

    request_epoch = int(timestamp)
    current_epoch = int(time.time()) if now_epoch_seconds is None else now_epoch_seconds
    if abs(current_epoch - request_epoch) > tolerance_seconds:
        msg = "webhook timestamp is outside the replay window"
        raise StaleSignatureError(msg)

    if not signature.startswith(SIGNATURE_PREFIX):
        msg = "unsupported signature algorithm"
        raise InvalidSignatureError(msg)

    expected = compute_signature(secret=secret, timestamp=timestamp, body=body)
    if not hmac.compare_digest(expected, signature):
        msg = "webhook signature does not match"
        raise InvalidSignatureError(msg)
