"""Deterministic pull-request description rendering.

The model never writes the PR body. Python composes it from structured,
redacted evidence metadata, the persisted patch plan, deterministic validation
results and the audit reference. This keeps regulated evidence free of raw logs,
storage keys and secrets while still giving reviewers reproducibility.
"""

from __future__ import annotations

from dataclasses import dataclass

from test_resolution.domain.hashing import sha256_hex
from test_resolution.domain.redaction import Redactor

MAX_TITLE_CHARS = 200
MAX_BODY_CHARS = 60_000
MAX_EVIDENCE_ITEMS = 50
MAX_VALIDATION_ITEMS = 32
MAX_LIST_ITEMS = 20

_redactor = Redactor(enabled=True)


@dataclass(frozen=True, slots=True)
class EvidenceSummary:
    evidence_id: str
    kind: str
    content_hash: str


@dataclass(frozen=True, slots=True)
class ValidationSummary:
    suite_name: str
    gate: str
    mandatory: bool
    status: str
    command: str
    duration_ms: int


@dataclass(frozen=True, slots=True)
class PullRequestContext:
    """All structured inputs required to render an auditable PR description."""

    execution_id: str
    correlation_id: str
    event_id: str
    repository: str
    base_commit_sha: str
    source_branch: str
    ci_run_id: str
    failed_tests: tuple[str, ...]
    failure_category: str
    confidence: float | None
    intended_behavior: str
    evidence: tuple[EvidenceSummary, ...]
    changed_files: tuple[str, ...]
    lines_added: int
    lines_removed: int
    risk_level: str
    policy_status: str
    protected_categories: tuple[str, ...]
    validation: tuple[ValidationSummary, ...]
    validation_status: str
    runner_identity: str | None
    remaining_uncertainty: tuple[str, ...]
    audit_reference: str


@dataclass(frozen=True, slots=True)
class PullRequestDraft:
    title: str
    body: str
    body_hash: str


def _clean(value: str, limit: int) -> str:
    """Remove control characters, redact secrets and bound user-controlled text."""

    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    printable = "".join(
        character for character in normalized if character in {"\n", "\t"} or ord(character) >= 32
    )
    redacted = _redactor.redact_text(printable).text
    collapsed = "\n".join(line.strip() for line in redacted.split("\n") if line.strip())
    if len(collapsed) > limit:
        return f"{collapsed[: limit - 1]}…"
    return collapsed


def _inline(value: str, limit: int = 300) -> str:
    cleaned = _clean(value, limit)
    return cleaned.replace("`", "'").replace("|", "/")


def _code(value: str, limit: int = 300) -> str:
    return f"`{_inline(value, limit)}`"


def _bullets(items: tuple[str, ...], *, empty: str, limit: int = MAX_LIST_ITEMS) -> str:
    if not items:
        return f"- {empty}"
    lines = [f"- {_inline(item)}" for item in items[:limit]]
    if len(items) > limit:
        lines.append(f"- … and {len(items) - limit} more")
    return "\n".join(lines)


_VALIDATION_HEADER = (
    "| Suite | Gate | Required | Result | Duration | Command |\n"
    "| --- | --- | --- | --- | --- | --- |"
)
_EMPTY_VALIDATION_TABLE = f"{_VALIDATION_HEADER}\n| — | — | — | not run | — | — |"


def _validation_table(items: tuple[ValidationSummary, ...]) -> str:
    if not items:
        return _EMPTY_VALIDATION_TABLE
    header = _VALIDATION_HEADER
    rows = [
        "| {name} | {gate} | {required} | {status} | {duration} ms | {command} |".format(
            name=_inline(item.suite_name, 64),
            gate=_inline(item.gate, 64),
            required="yes" if item.mandatory else "no",
            status=_inline(item.status, 32),
            duration=item.duration_ms,
            command=_code(item.command, 240),
        )
        for item in items[:MAX_VALIDATION_ITEMS]
    ]
    if len(items) > MAX_VALIDATION_ITEMS:
        rows.append(f"| … | … | … | {len(items) - MAX_VALIDATION_ITEMS} more suites | … | … |")
    return "\n".join([header, *rows])


def render_pull_request(context: PullRequestContext) -> PullRequestDraft:
    """Render a deterministic, bounded, fully quoted PR title and body."""

    repository = _inline(context.repository, 255)
    category = _inline(context.failure_category, 64)
    title = f"[agent] Fix {category} failure in {repository}"
    if len(title) > MAX_TITLE_CHARS:
        title = title[: MAX_TITLE_CHARS - 1] + "…"

    confidence = "not recorded" if context.confidence is None else f"{context.confidence:.2f}"
    failed_tests = tuple(f"{test}" for test in context.failed_tests[:MAX_LIST_ITEMS])
    evidence_lines = [
        f"- {_code(item.evidence_id, 128)} — {_inline(item.kind, 64)} — "
        f"sha256:{_inline(item.content_hash, 64)}"
        for item in context.evidence[:MAX_EVIDENCE_ITEMS]
    ]
    if len(context.evidence) > MAX_EVIDENCE_ITEMS:
        evidence_lines.append(f"- … and {len(context.evidence) - MAX_EVIDENCE_ITEMS} more")
    if not evidence_lines:
        evidence_lines = ["- No evidence references were recorded."]

    protected = ", ".join(_inline(item, 64) for item in context.protected_categories) or "none"
    uncertainty = tuple(context.remaining_uncertainty) or (
        "The producer's confidence and human review remain the final controls.",
    )
    changed = (
        ", ".join(_code(path, 256) for path in context.changed_files[:MAX_LIST_ITEMS]) or "none"
    )
    runner = _inline(
        context.runner_identity or "local disposable sandbox (no pinned image digest)",
        255,
    )

    body = f"""## Agent execution
- Execution ID: {_code(context.execution_id, 64)}
- Correlation ID: {_code(context.correlation_id, 128)}
- Audit trail reference: {_code(context.audit_reference, 256)}
- CI failure event: {_code(context.event_id, 64)}
- CI run: {_code(context.ci_run_id, 255)}
- Repository: {_code(context.repository, 255)}
- Base commit: {_code(context.base_commit_sha, 64)}
- Source branch: {_code(context.source_branch, 255)}

## Failure summary
{_bullets(failed_tests, empty="No failed test identifiers were recorded.")}
- Failure category: {_inline(category, 64)}
- Classification confidence: {confidence}
- Root cause / intended behavior: {_inline(context.intended_behavior, 2_000)}

## Evidence references
{chr(10).join(evidence_lines)}

## Changes
- Changed files: {changed}
- Lines added / removed: {context.lines_added} / {context.lines_removed}
- Effective risk: {_inline(context.risk_level, 32)}
- Deterministic policy status: {_inline(context.policy_status, 64)}
- Protected categories requiring specialist review: {protected}

## Validation
{_validation_table(context.validation)}
- Overall deterministic validation: {_inline(context.validation_status, 32)}
- Isolated runner: {runner}
- Raw reports are redacted, bounded artifacts; they are not embedded in this PR.

## Security and policy
- This pull request was created by the automated resolution agent, not by a human.
- The agent never merges, deploys, approves its own change or bypasses branch protection.
- CODEOWNERS, mandatory reviews, required checks and repository branch protection remain enforced.
- Human review is mandatory before any merge.

## Remaining uncertainty
{_bullets(uncertainty, empty="None recorded.")}

## Audit
- Execution audit chain: {_code(context.audit_reference, 256)}
- Component: automated test failure resolution agent
"""

    body = body.strip() + "\n"
    if len(body) > MAX_BODY_CHARS:
        msg = "rendered pull request body exceeds the configured safety bound"
        raise ValueError(msg)
    return PullRequestDraft(title=title, body=body, body_hash=sha256_hex(body))
