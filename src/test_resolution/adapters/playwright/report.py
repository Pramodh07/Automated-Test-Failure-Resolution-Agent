"""Playwright JSON report parser.

Reports are untrusted data. Parsing is bounded in bytes, JSON nesting and node
count, and never executes report content. Only failed observations are
extracted for evidence and signature generation.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from test_resolution.domain.errors import UnsupportedArtifactTypeError
from test_resolution.domain.evidence import FailureObservation, ensure_json_depth

_DEFAULT_MAX_NODES = 20_000
_MAX_FAILURES = 100
_FAILED_STATUSES = frozenset({"failed", "timedOut", "interrupted"})


class PlaywrightError(BaseModel):
    model_config = ConfigDict(extra="ignore")

    message: str = ""
    stack: str | None = None


class PlaywrightResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: str = "passed"
    retry: int = Field(default=0, ge=0)
    error: PlaywrightError | None = None


class PlaywrightTest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    projectName: str = "unknown"
    results: list[PlaywrightResult] = Field(default_factory=list)


class PlaywrightSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = ""
    file: str | None = None
    tests: list[PlaywrightTest] = Field(default_factory=list)


class PlaywrightSuite(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = ""
    file: str | None = None
    suites: list[PlaywrightSuite] = Field(default_factory=list)
    specs: list[PlaywrightSpec] = Field(default_factory=list)


class PlaywrightReport(BaseModel):
    model_config = ConfigDict(extra="ignore")

    suites: list[PlaywrightSuite] = Field(default_factory=list)
    errors: list[PlaywrightError] = Field(default_factory=list)


PlaywrightSuite.model_rebuild()


def _count_nodes(report: PlaywrightReport) -> int:
    total = 0
    stack: list[PlaywrightSuite] = list(report.suites)
    while stack:
        suite = stack.pop()
        total += 1 + len(suite.specs)
        for spec in suite.specs:
            total += len(spec.tests)
            total += sum(len(test.results) for test in spec.tests)
        stack.extend(suite.suites)
        if total > _DEFAULT_MAX_NODES:
            return total
    return total


def parse_playwright_report(
    data: bytes,
    *,
    max_bytes: int,
    max_nodes: int = _DEFAULT_MAX_NODES,
) -> PlaywrightReport:
    """Parse and bound a Playwright JSON report."""

    if not data or len(data) > max_bytes:
        msg = "playwright report is empty or exceeds the configured size limit"
        raise UnsupportedArtifactTypeError(msg)
    try:
        decoded = data.decode("utf-8")
        raw: Any = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        msg = "playwright report is not valid UTF-8 JSON"
        raise UnsupportedArtifactTypeError(msg) from exc

    ensure_json_depth(raw)
    try:
        report = PlaywrightReport.model_validate(raw)
    except ValidationError as exc:
        msg = "playwright report does not match the supported schema"
        raise UnsupportedArtifactTypeError(msg) from exc

    if _count_nodes(report) > max_nodes:
        msg = f"playwright report exceeds the {max_nodes}-node limit"
        raise UnsupportedArtifactTypeError(msg)
    return report


def _error_type(message: str) -> str:
    prefix = message.split(":", 1)[0].strip()
    if 1 <= len(prefix) <= 128 and prefix.replace("_", "").replace(".", "").isalnum():
        return prefix
    return "Error"


def extract_failures(
    report: PlaywrightReport,
    *,
    limit: int = _MAX_FAILURES,
) -> list[FailureObservation]:
    """Return failed test observations in report order, deduplicated."""

    observations: list[FailureObservation] = []
    seen: set[tuple[str, str]] = set()

    def visit(suite: PlaywrightSuite, inherited_file: str | None) -> None:
        if len(observations) >= limit:
            return
        suite_file = suite.file or inherited_file
        for spec in suite.specs:
            file_path = spec.file or suite_file or "unknown"
            for test in spec.tests:
                if len(observations) >= limit:
                    return
                failing = [
                    result
                    for result in test.results
                    if result.status in _FAILED_STATUSES or result.error is not None
                ]
                if not failing:
                    continue
                result = failing[-1]
                message = (
                    result.error.message
                    if result.error is not None and result.error.message
                    else "Playwright test failed"
                )
                stack = result.error.stack if result.error is not None else None
                test_id = f"{file_path}::{spec.title}" if spec.title else file_path
                key = (test_id, test.projectName)
                if key in seen:
                    continue
                seen.add(key)
                observations.append(
                    FailureObservation(
                        test_id=test_id[:512],
                        file=file_path[:1024],
                        project=test.projectName[:64],
                        retry=result.retry,
                        error_type=_error_type(message),
                        error_message=message[:2000],
                        stack=stack,
                    )
                )
        for child in suite.suites:
            visit(child, suite_file)

    for suite in report.suites:
        visit(suite, None)
    return observations
