"""Unit tests for the bounded Playwright report parser."""

from __future__ import annotations

import json
from typing import Any

import pytest

from test_resolution.adapters.playwright.report import (
    extract_failures,
    parse_playwright_report,
)
from test_resolution.domain.errors import UnsupportedArtifactTypeError


def report(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "suites": [
            {
                "title": "root",
                "file": "tests/checkout.spec.ts",
                "specs": [
                    {
                        "title": "checkout succeeds",
                        "file": "tests/checkout.spec.ts",
                        "tests": [
                            {
                                "projectName": "chromium",
                                "results": [
                                    {
                                        "status": "failed",
                                        "retry": 0,
                                        "error": {
                                            "message": "TimeoutError: locator.click timed out",
                                            "stack": (
                                                "at CheckoutPage.submit "
                                                "(/repo/tests/pages/checkout.ts:42:13)"
                                            ),
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ]
    }
    payload.update(overrides)
    return payload


def encode(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload).encode()


def test_failed_test_is_extracted() -> None:
    parsed = parse_playwright_report(encode(report()), max_bytes=10_000)
    failures = extract_failures(parsed)

    assert len(failures) == 1
    failure = failures[0]
    assert failure.test_id == "tests/checkout.spec.ts::checkout succeeds"
    assert failure.file == "tests/checkout.spec.ts"
    assert failure.project == "chromium"
    assert failure.error_type == "TimeoutError"
    assert "locator.click" in failure.error_message
    assert failure.stack is not None


def test_passed_and_skipped_tests_are_ignored() -> None:
    payload = report()
    payload["suites"][0]["specs"][0]["tests"][0]["results"] = [
        {"status": "passed", "retry": 0},
        {"status": "skipped", "retry": 1},
    ]

    failures = extract_failures(parse_playwright_report(encode(payload), max_bytes=10_000))

    assert failures == []


@pytest.mark.parametrize("status", ["failed", "timedOut", "interrupted"])
def test_all_failure_statuses_are_recognised(status: str) -> None:
    payload = report()
    payload["suites"][0]["specs"][0]["tests"][0]["results"][0]["status"] = status

    failures = extract_failures(parse_playwright_report(encode(payload), max_bytes=10_000))

    assert len(failures) == 1


def test_error_without_status_is_still_a_failure() -> None:
    payload = report()
    result = payload["suites"][0]["specs"][0]["tests"][0]["results"][0]
    result["status"] = "passed"
    result["error"] = {"message": "Error: boom"}

    failures = extract_failures(parse_playwright_report(encode(payload), max_bytes=10_000))

    assert len(failures) == 1


def test_latest_retry_error_is_used() -> None:
    payload = report()
    payload["suites"][0]["specs"][0]["tests"][0]["results"] = [
        {"status": "failed", "retry": 0, "error": {"message": "TimeoutError: first"}},
        {"status": "failed", "retry": 1, "error": {"message": "AssertionError: second"}},
    ]

    failures = extract_failures(parse_playwright_report(encode(payload), max_bytes=10_000))

    assert failures[0].retry == 1
    assert failures[0].error_type == "AssertionError"


def test_duplicate_test_and_project_is_reported_once() -> None:
    payload = report()
    duplicate = payload["suites"][0]["specs"][0]
    payload["suites"][0]["specs"].append(duplicate)

    failures = extract_failures(parse_playwright_report(encode(payload), max_bytes=10_000))

    assert len(failures) == 1


def test_nested_suites_inherit_the_parent_file() -> None:
    payload = {
        "suites": [
            {
                "title": "outer",
                "file": "tests/nested.spec.ts",
                "suites": [
                    {
                        "title": "inner",
                        "specs": [
                            {
                                "title": "nested failure",
                                "tests": [
                                    {
                                        "projectName": "webkit",
                                        "results": [
                                            {
                                                "status": "failed",
                                                "error": {"message": "Error: nested"},
                                            }
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ]
    }

    failures = extract_failures(parse_playwright_report(encode(payload), max_bytes=10_000))

    assert failures[0].file == "tests/nested.spec.ts"
    assert failures[0].test_id == "tests/nested.spec.ts::nested failure"


def test_failure_limit_is_enforced() -> None:
    payload = report()
    tests = payload["suites"][0]["specs"][0]["tests"]
    for index in range(5):
        tests.append(
            {
                "projectName": f"project-{index}",
                "results": [{"status": "failed", "error": {"message": "Error: x"}}],
            }
        )

    failures = extract_failures(
        parse_playwright_report(encode(payload), max_bytes=10_000),
        limit=2,
    )

    assert len(failures) == 2


def test_invalid_json_is_rejected() -> None:
    with pytest.raises(UnsupportedArtifactTypeError):
        parse_playwright_report(b"{not json}", max_bytes=10_000)


def test_non_utf8_report_is_rejected() -> None:
    with pytest.raises(UnsupportedArtifactTypeError):
        parse_playwright_report(b"\xff\xfe{}", max_bytes=10_000)


def test_oversized_report_is_rejected() -> None:
    with pytest.raises(UnsupportedArtifactTypeError):
        parse_playwright_report(encode(report()), max_bytes=10)


def test_empty_report_is_rejected() -> None:
    with pytest.raises(UnsupportedArtifactTypeError):
        parse_playwright_report(b"", max_bytes=10_000)


def test_schema_mismatch_is_rejected() -> None:
    with pytest.raises(UnsupportedArtifactTypeError):
        parse_playwright_report(b'{"suites": "not-a-list"}', max_bytes=10_000)


def test_deeply_nested_report_is_rejected() -> None:
    nested: Any = {"suites": []}
    for _ in range(80):
        nested = {"suites": [nested]}

    with pytest.raises(UnsupportedArtifactTypeError):
        parse_playwright_report(encode(nested), max_bytes=100_000)


def test_node_limit_is_enforced() -> None:
    with pytest.raises(UnsupportedArtifactTypeError):
        parse_playwright_report(encode(report()), max_bytes=10_000, max_nodes=1)


def test_unknown_fields_are_ignored() -> None:
    payload = report()
    payload["extra"] = {"ignored": True}
    payload["suites"][0]["unknown"] = "ignored"

    parsed = parse_playwright_report(encode(payload), max_bytes=10_000)

    assert len(extract_failures(parsed)) == 1
