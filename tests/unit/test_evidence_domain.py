"""Unit tests for evidence policy helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from test_resolution.domain.enums import EvidenceKind
from test_resolution.domain.errors import (
    ArtifactTooLargeError,
    EmptyArtifactError,
    InvalidArtifactReferenceError,
    UnsupportedArtifactTypeError,
)
from test_resolution.domain.events import ArtifactReferences
from test_resolution.domain.evidence import (
    artifact_reference_items,
    content_hash,
    detect_mime_type,
    ensure_artifact_size,
    ensure_json_depth,
    ensure_total_size,
    expires_at,
    is_text_kind,
    storage_key_for,
    validate_artifact_reference,
)

EXECUTION_ID = UUID("00000000-0000-0000-0000-000000000001")
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 16
ZIP = b"PK\x03\x04" + b"\x00" * 16


@pytest.mark.parametrize(
    "reference",
    ["artifact-7f3c-report", "report:1234", "A.b_c-1"],
)
def test_safe_references_are_accepted(reference: str) -> None:
    assert validate_artifact_reference(reference) == reference


@pytest.mark.parametrize(
    "reference",
    [
        "",
        "../etc/passwd",
        "/absolute/path",
        "C:\\temp\\file",
        "https://example.com/report.json",
        "folder/report.json",
        "bad reference",
        "a" * 300,
    ],
)
def test_unsafe_references_are_rejected(reference: str) -> None:
    with pytest.raises(InvalidArtifactReferenceError):
        validate_artifact_reference(reference)


def test_reference_items_follow_collection_order() -> None:
    references = ArtifactReferences(
        playwright_report="report",
        trace="trace",
        screenshot="screenshot",
        console_log="console",
        network_log="network",
    )

    items = artifact_reference_items(references)

    assert [kind for kind, _ in items] == [
        EvidenceKind.PLAYWRIGHT_REPORT,
        EvidenceKind.TRACE,
        EvidenceKind.SCREENSHOT,
        EvidenceKind.CONSOLE_LOG,
        EvidenceKind.NETWORK_LOG,
    ]


def test_absent_references_are_omitted() -> None:
    items = artifact_reference_items(ArtifactReferences(playwright_report="report"))

    assert items == ((EvidenceKind.PLAYWRIGHT_REPORT, "report"),)


def test_text_and_binary_kinds_are_classified() -> None:
    assert is_text_kind(EvidenceKind.PLAYWRIGHT_REPORT) is True
    assert is_text_kind(EvidenceKind.CONSOLE_LOG) is True
    assert is_text_kind(EvidenceKind.TRACE) is False
    assert is_text_kind(EvidenceKind.SCREENSHOT) is False


def test_size_limits_reject_empty_and_oversized_artifacts() -> None:
    with pytest.raises(EmptyArtifactError):
        ensure_artifact_size(kind=EvidenceKind.CONSOLE_LOG, size=0, max_bytes=10)
    with pytest.raises(ArtifactTooLargeError):
        ensure_artifact_size(kind=EvidenceKind.CONSOLE_LOG, size=11, max_bytes=10)


def test_total_size_limit_uses_a_distinct_code() -> None:
    with pytest.raises(ArtifactTooLargeError) as error:
        ensure_total_size(current_bytes=8, new_bytes=5, max_bytes=10)

    assert error.value.code == "execution_size_limit"


def test_text_mime_detection() -> None:
    assert detect_mime_type(kind=EvidenceKind.CONSOLE_LOG, data=b"hello") == "text/plain"
    assert detect_mime_type(kind=EvidenceKind.CONSOLE_LOG, data=b'{"a": 1}') == "application/json"
    assert (
        detect_mime_type(kind=EvidenceKind.PLAYWRIGHT_REPORT, data=b'{"suites": []}')
        == "application/json"
    )


def test_invalid_text_and_report_are_rejected() -> None:
    with pytest.raises(UnsupportedArtifactTypeError):
        detect_mime_type(kind=EvidenceKind.CONSOLE_LOG, data=b"\xff\xfe")
    with pytest.raises(UnsupportedArtifactTypeError):
        detect_mime_type(kind=EvidenceKind.CONSOLE_LOG, data=b"hello\x00world")
    with pytest.raises(UnsupportedArtifactTypeError):
        detect_mime_type(kind=EvidenceKind.PLAYWRIGHT_REPORT, data=b"not json")
    with pytest.raises(UnsupportedArtifactTypeError):
        detect_mime_type(kind=EvidenceKind.PLAYWRIGHT_REPORT, data=b"{not json}")


def test_binary_mime_detection_uses_magic_bytes() -> None:
    assert detect_mime_type(kind=EvidenceKind.TRACE, data=ZIP) == "application/zip"
    assert detect_mime_type(kind=EvidenceKind.SCREENSHOT, data=PNG) == "image/png"
    assert detect_mime_type(kind=EvidenceKind.SCREENSHOT, data=JPEG) == "image/jpeg"
    assert (
        detect_mime_type(
            kind=EvidenceKind.SCREENSHOT,
            data=b"RIFF\x00\x00\x00\x00WEBPVP8 ",
        )
        == "image/webp"
    )


def test_binary_type_mismatch_is_rejected() -> None:
    with pytest.raises(UnsupportedArtifactTypeError):
        detect_mime_type(kind=EvidenceKind.TRACE, data=b"not a zip")
    with pytest.raises(UnsupportedArtifactTypeError):
        detect_mime_type(kind=EvidenceKind.SCREENSHOT, data=ZIP)
    with pytest.raises(UnsupportedArtifactTypeError):
        detect_mime_type(kind=EvidenceKind.SCREENSHOT, data=b"RIFF\x00\x00\x00\x00NOPE")


def test_json_depth_limit_rejects_deep_nesting() -> None:
    value: object = "leaf"
    for _ in range(70):
        value = {"nested": value}

    with pytest.raises(UnsupportedArtifactTypeError):
        ensure_json_depth(value)


def test_storage_keys_are_content_addressed_and_safe() -> None:
    digest = content_hash(b"redacted evidence")
    key = storage_key_for(
        execution_id=EXECUTION_ID,
        kind=EvidenceKind.CONSOLE_LOG,
        content_hash=digest,
    )

    assert key == f"executions/{EXECUTION_ID}/evidence/console_log/{digest}"


def test_storage_key_requires_a_sha256_digest() -> None:
    with pytest.raises(ValueError):
        storage_key_for(
            execution_id=EXECUTION_ID,
            kind=EvidenceKind.CONSOLE_LOG,
            content_hash="not-a-digest",
        )


def test_content_hash_is_stable_sha256() -> None:
    assert content_hash(b"abc") == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )


def test_expiry_requires_aware_time_and_positive_retention() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)

    assert expires_at(now=now, retention_days=30) == now + timedelta(days=30)
    with pytest.raises(ValueError):
        expires_at(now=datetime(2026, 1, 1), retention_days=30)
    with pytest.raises(ValueError):
        expires_at(now=now, retention_days=0)


def test_failure_observation_defaults() -> None:
    from test_resolution.domain.evidence import FailureObservation

    observation = FailureObservation(
        test_id="checkout.spec.ts::works",
        file="checkout.spec.ts",
        project="chromium",
        retry=0,
        error_type="Error",
        error_message="boom",
    )

    assert observation.stack is None


def test_execution_ids_are_used_verbatim() -> None:
    execution_id = uuid4()
    key = storage_key_for(
        execution_id=execution_id,
        kind=EvidenceKind.TRACE,
        content_hash=content_hash(b"trace"),
    )

    assert str(execution_id) in key
