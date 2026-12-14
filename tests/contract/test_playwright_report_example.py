"""Contract test: the published Playwright report stays parseable."""

from __future__ import annotations

import json
from pathlib import Path

from test_resolution.adapters.playwright.report import (
    extract_failures,
    parse_playwright_report,
)
from test_resolution.domain.redaction import Redactor

EXAMPLE_PATH = Path(__file__).resolve().parents[2] / "examples" / "sanitized-playwright-report.json"


def test_example_report_is_parseable_and_extracts_the_failure() -> None:
    data = EXAMPLE_PATH.read_bytes()
    report = parse_playwright_report(data, max_bytes=1_000_000)
    failures = extract_failures(report)

    assert len(failures) == 1
    assert failures[0].test_id == "tests/checkout.spec.ts::checkout succeeds with a saved card"
    assert failures[0].error_type == "TimeoutError"
    assert "Pay now" in failures[0].error_message


def test_example_report_contains_no_sensitive_values() -> None:
    raw = json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))

    result = Redactor().redact_json(raw)

    assert result.findings == ()
    assert result.text == json.dumps(
        raw,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
