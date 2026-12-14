"""Contract test: the published example stays valid against the event schema."""

from __future__ import annotations

import json
from pathlib import Path

from test_resolution.domain.events import FailureEvent

EXAMPLE_PATH = Path(__file__).resolve().parents[2] / "examples" / "failure-event.json"


def test_example_failure_event_matches_schema() -> None:
    payload = json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))
    event = FailureEvent.model_validate(payload)

    assert event.event_id == "3f0f8f2a-2b1c-4f3d-9e4a-6b7c8d9e0f12"
    assert event.failed_tests[0].file == "tests/checkout.spec.ts"
    assert event.artifact_references.playwright_report == "artifact-7f3c-report"
