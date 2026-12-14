"""Unit tests for signed webhook authentication and replay protection."""

from __future__ import annotations

import pytest

from test_resolution.domain.signature import (
    InvalidSignatureError,
    MissingSignatureError,
    StaleSignatureError,
    WebhookNotConfiguredError,
    compute_signature,
    verify_signature,
)

SECRET = "unit-test-secret"
BODY = b'{"event_id":"3f0f8f2a-2b1c-4f3d-9e4a-6b7c8d9e0f12"}'
NOW = 1_700_000_000
TIMESTAMP = str(NOW)


def sign(secret: str = SECRET, timestamp: str = TIMESTAMP, body: bytes = BODY) -> str:
    return compute_signature(secret=secret, timestamp=timestamp, body=body)


def test_valid_signature_is_accepted() -> None:
    verify_signature(
        secret=SECRET,
        timestamp=TIMESTAMP,
        signature=sign(),
        body=BODY,
        tolerance_seconds=300,
        now_epoch_seconds=NOW,
    )


@pytest.mark.parametrize(
    ("timestamp", "signature", "body", "expected"),
    [
        (None, "sha256=00", BODY, MissingSignatureError),
        (TIMESTAMP, None, BODY, MissingSignatureError),
        (TIMESTAMP, "md5=00", BODY, InvalidSignatureError),
        (TIMESTAMP, "sha256=deadbeef", BODY, InvalidSignatureError),
        ("not-a-number", sign(), BODY, InvalidSignatureError),
        (str(NOW - 301), sign(timestamp=str(NOW - 301)), BODY, StaleSignatureError),
        (str(NOW + 301), sign(timestamp=str(NOW + 301)), BODY, StaleSignatureError),
    ],
)
def test_invalid_authentication_is_rejected(
    timestamp: str | None,
    signature: str | None,
    body: bytes,
    expected: type[Exception],
) -> None:
    with pytest.raises(expected):
        verify_signature(
            secret=SECRET,
            timestamp=timestamp,
            signature=signature,
            body=body,
            tolerance_seconds=300,
            now_epoch_seconds=NOW,
        )


def test_tampered_body_breaks_signature() -> None:
    with pytest.raises(InvalidSignatureError):
        verify_signature(
            secret=SECRET,
            timestamp=TIMESTAMP,
            signature=sign(),
            body=BODY + b" ",
            tolerance_seconds=300,
            now_epoch_seconds=NOW,
        )


def test_wrong_secret_is_rejected() -> None:
    with pytest.raises(InvalidSignatureError):
        verify_signature(
            secret="different-secret",
            timestamp=TIMESTAMP,
            signature=sign(),
            body=BODY,
            tolerance_seconds=300,
            now_epoch_seconds=NOW,
        )


def test_unconfigured_secret_fails_closed() -> None:
    with pytest.raises(WebhookNotConfiguredError):
        verify_signature(
            secret="",
            timestamp=TIMESTAMP,
            signature=sign(),
            body=BODY,
            tolerance_seconds=300,
            now_epoch_seconds=NOW,
        )
