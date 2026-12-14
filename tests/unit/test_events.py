"""Unit tests for CI failure-event validation."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from test_resolution.domain.events import FailureEvent


def valid_payload() -> dict[str, Any]:
    return {
        "event_id": "3f0f8f2a-2b1c-4f3d-9e4a-6b7c8d9e0f12",
        "schema_version": "1.0",
        "provider": "github_actions",
        "repository": "bank/example-repo",
        "commit_sha": "0123456789abcdef0123456789abcdef01234567",
        "branch": "feature/checkout-fix",
        "run_id": "run-123",
        "job_id": "job-456",
        "environment": "ephemeral-test",
        "test_framework": "playwright",
        "test_run_timestamp": "2026-01-01T12:00:00Z",
        "failed_tests": [
            {
                "test_id": "checkout.spec.ts::checkout succeeds",
                "file": "tests/checkout.spec.ts",
                "project": "chromium",
                "retry": 0,
                "error_type": "TimeoutError",
                "error_summary": "Expected locator did not become visible",
            }
        ],
        "artifact_references": {
            "playwright_report": "artifact-abc123",
            "trace": "artifact-trace-1",
        },
    }


def test_valid_event_parses_and_builds_idempotency_key() -> None:
    event = FailureEvent.model_validate(valid_payload())
    assert event.repository == "bank/example-repo"
    assert event.failed_tests[0].retry == 0
    assert event.idempotency_key == f"failure-event:{event.event_id}"
    assert event.artifact_references.trace == "artifact-trace-1"


def test_event_is_immutable() -> None:
    event = FailureEvent.model_validate(valid_payload())
    with pytest.raises(ValidationError):
        event.repository = "other/repo"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("schema_version",), "2.0"),
        (("provider",), "unknown_ci"),
        (("commit_sha",), "not-a-sha"),
        (("repository",), "bank"),
        (("repository",), "bank/../other"),
        (("branch",), "../main"),
        (("branch",), "feature branch"),
        (("branch",), "feature//x"),
        (("branch",), "release.lock"),
        (("environment",), "prod env"),
        (("test_framework",), "selenium"),
        (("failed_tests",), []),
    ],
)
def test_invalid_event_fields_are_rejected(path: tuple[str, ...], value: object) -> None:
    payload = valid_payload()
    target: dict[str, Any] = payload
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ValidationError):
        FailureEvent.model_validate(payload)


@pytest.mark.parametrize(
    "artifact_value",
    [
        "https://bucket.example.com/report.json",
        "s3://bucket/report.json",
        "/absolute/path/report.json",
        "../../etc/passwd",
        "artifact with spaces",
    ],
)
def test_artifact_urls_and_paths_are_rejected(artifact_value: str) -> None:
    payload = valid_payload()
    payload["artifact_references"]["playwright_report"] = artifact_value
    with pytest.raises(ValidationError):
        FailureEvent.model_validate(payload)


@pytest.mark.parametrize(
    "artifact_value",
    ["../escape.json", "/absolute/report.json", "https://example.com/report.json", "a b"],
)
def test_artifact_references_reject_traversal(artifact_value: str) -> None:
    payload = valid_payload()
    payload["artifact_references"]["trace"] = artifact_value
    with pytest.raises(ValidationError):
        FailureEvent.model_validate(payload)


def test_naive_timestamp_is_rejected() -> None:
    payload = valid_payload()
    payload["test_run_timestamp"] = "2026-01-01T12:00:00"
    with pytest.raises(ValidationError, match="timezone-aware"):
        FailureEvent.model_validate(payload)


@pytest.mark.parametrize(
    "test_file",
    ["/etc/passwd", "../secrets.ts", "tests\\checkout.spec.ts", "tests/../../escape.ts"],
)
def test_absolute_or_traversing_test_files_are_rejected(test_file: str) -> None:
    payload = valid_payload()
    payload["failed_tests"][0]["file"] = test_file
    with pytest.raises(ValidationError):
        FailureEvent.model_validate(payload)


def test_unknown_fields_are_rejected() -> None:
    payload = valid_payload()
    payload["unexpected"] = "value"
    with pytest.raises(ValidationError):
        FailureEvent.model_validate(payload)
