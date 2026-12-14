"""Deterministic, redacted pull-request rendering tests."""

from __future__ import annotations

from test_resolution.domain.pull_requests import (
    MAX_BODY_CHARS,
    MAX_TITLE_CHARS,
    EvidenceSummary,
    PullRequestContext,
    ValidationSummary,
    render_pull_request,
)


def context(**overrides: object) -> PullRequestContext:
    values: dict[str, object] = {
        "execution_id": "11111111-1111-1111-1111-111111111111",
        "correlation_id": "corr-1",
        "event_id": "22222222-2222-2222-2222-222222222222",
        "repository": "bank/example-checkout",
        "base_commit_sha": "a" * 40,
        "source_branch": "feature/checkout",
        "ci_run_id": "run-1",
        "failed_tests": ("tests/checkout.spec.ts::totals",),
        "failure_category": "application_bug",
        "confidence": 0.92,
        "intended_behavior": "Correct the checkout total.",
        "evidence": (
            EvidenceSummary(
                evidence_id="33333333-3333-3333-3333-333333333333",
                kind="playwright_report",
                content_hash="b" * 64,
            ),
        ),
        "changed_files": ("src/cart.py",),
        "lines_added": 1,
        "lines_removed": 1,
        "risk_level": "low",
        "policy_status": "allowed",
        "protected_categories": (),
        "validation": (
            ValidationSummary(
                suite_name="unit",
                gate="unit_tests",
                mandatory=True,
                status="passed",
                command="pytest tests",
                duration_ms=12,
            ),
        ),
        "validation_status": "passed",
        "runner_identity": "sha256:" + "c" * 64,
        "remaining_uncertainty": (),
        "audit_reference": "execution/11111111/audit-chain",
    }
    values.update(overrides)
    return PullRequestContext(**values)  # type: ignore[arg-type]


def test_body_contains_reproducible_evidence_and_human_review_rule() -> None:
    draft = render_pull_request(context())

    assert len(draft.body_hash) == 64
    assert "11111111-1111-1111-1111-111111111111" in draft.body
    assert "a" * 40 in draft.body
    assert "| unit | unit_tests | yes | passed | 12 ms | `pytest tests` |" in draft.body
    assert "sha256:" + "c" * 64 in draft.body
    assert "never merges" in draft.body.lower()
    assert "Human review is mandatory before any merge." in draft.body
    assert draft.title.startswith("[agent] Fix application_bug failure")


def test_secrets_are_redacted_from_rendered_text() -> None:
    draft = render_pull_request(
        context(
            intended_behavior=(
                "Rotate the credential password=hunter2 and token="
                "ghp_abcdefghijklmnopqrstuvwxyz0123456789 before merging."
            )
        )
    )

    assert "hunter2" not in draft.body
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in draft.body
    assert "REDACTED" in draft.body


def test_control_characters_and_bounds_are_enforced() -> None:
    draft = render_pull_request(
        context(
            intended_behavior="line one\x00\nline two",
            changed_files=tuple(f"src/generated/module_{index}.py" for index in range(200)),
            failed_tests=tuple(f"tests/test_{index}.spec.ts::case" for index in range(200)),
        )
    )

    assert "\x00" not in draft.body
    assert len(draft.title) <= MAX_TITLE_CHARS
    assert len(draft.body) <= MAX_BODY_CHARS
    assert "tests/test_19.spec.ts" in draft.body
    assert "tests/test_20.spec.ts" not in draft.body


def test_high_risk_and_protected_categories_are_visible() -> None:
    draft = render_pull_request(
        context(
            risk_level="critical",
            protected_categories=("payments", "audit_logging"),
            remaining_uncertainty=("A specialist must confirm the ledger behaviour.",),
        )
    )

    assert "critical" in draft.body
    assert "payments" in draft.body
    assert "audit_logging" in draft.body
    assert "A specialist must confirm the ledger behaviour." in draft.body
