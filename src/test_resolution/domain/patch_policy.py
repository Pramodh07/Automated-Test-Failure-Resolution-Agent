"""Deterministic patch policy.

The model may propose a plan, but it never decides whether the plan is
acceptable. This module rejects unsafe paths and scope violations, scans added
lines for secrets, blocks test weakening and routes protected financial or
security paths to mandatory security review.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from fnmatch import fnmatchcase

from test_resolution.domain.enums import PatchPolicyStatus, RiskLevel
from test_resolution.domain.patches import (
    ChangeKind,
    ParsedDiff,
    PatchPlanProposal,
    higher_risk,
)
from test_resolution.domain.secret_scanning import SecretFinding, scan_parsed_diff

# Paths that must never be changed autonomously. A match is not necessarily a
# hard denial: it forces security-team review and a CRITICAL/HIGH risk level.
PROTECTED_PATH_RULES: tuple[tuple[str, str], ...] = (
    ("authentication", "auth/*"),
    ("authentication", "*/auth/*"),
    ("authentication", "authentication/*"),
    ("authentication", "*/authentication/*"),
    ("authorization", "authorization/*"),
    ("authorization", "*/authorization/*"),
    ("identity_access", "iam/*"),
    ("identity_access", "*/iam/*"),
    ("identity_access", "identity/*"),
    ("identity_access", "*/identity/*"),
    ("cryptography", "crypto/*"),
    ("cryptography", "*/crypto/*"),
    ("cryptography", "keys/*"),
    ("cryptography", "*/keys/*"),
    ("payments", "payment/*"),
    ("payments", "*/payment/*"),
    ("payments", "payments/*"),
    ("payments", "*/payments/*"),
    ("ledger", "ledger/*"),
    ("ledger", "*/ledger/*"),
    ("settlement", "settlement/*"),
    ("settlement", "*/settlement/*"),
    ("transactions", "transaction/*"),
    ("transactions", "*/transaction/*"),
    ("transactions", "transactions/*"),
    ("transactions", "*/transactions/*"),
    ("billing", "billing/*"),
    ("billing", "*/billing/*"),
    ("fraud", "fraud/*"),
    ("fraud", "*/fraud/*"),
    ("aml", "aml/*"),
    ("aml", "*/aml/*"),
    ("kyc", "kyc/*"),
    ("kyc", "*/kyc/*"),
    ("audit_logging", "audit/*"),
    ("audit_logging", "*/audit/*"),
    ("audit_logging", "audit_log/*"),
    ("audit_logging", "*/audit_log/*"),
    ("audit_logging", "logging/*"),
    ("audit_logging", "*/logging/*"),
    ("privacy", "privacy/*"),
    ("privacy", "*/privacy/*"),
    ("data_retention", "retention/*"),
    ("data_retention", "*/retention/*"),
    ("pii", "pii/*"),
    ("pii", "*/pii/*"),
    ("secrets", ".env*"),
    ("secrets", "*/.env*"),
    ("secrets", "secrets/*"),
    ("secrets", "*/secrets/*"),
    ("certificates", "*.pem"),
    ("certificates", "*/*.pem"),
    ("certificates", "*.key"),
    ("certificates", "*/*.key"),
    ("certificates", "*.crt"),
    ("certificates", "*/*.crt"),
    ("certificates", "*.p12"),
    ("certificates", "*/*.p12"),
    ("certificates", "*.pfx"),
    ("certificates", "*/*.pfx"),
    ("infrastructure", "terraform/*"),
    ("infrastructure", "*/terraform/*"),
    ("infrastructure", "helm/*"),
    ("infrastructure", "*/helm/*"),
    ("infrastructure", "k8s/*"),
    ("infrastructure", "*/k8s/*"),
    ("infrastructure", "kubernetes/*"),
    ("infrastructure", "*/kubernetes/*"),
    ("infrastructure", "infra/*"),
    ("infrastructure", "*/infra/*"),
    ("ci_security", ".github/*"),
    ("ci_security", "*/.github/*"),
    ("ci_security", ".gitlab-ci.yml"),
    ("ci_security", "*/.gitlab-ci.yml"),
    ("ci_security", "Jenkinsfile"),
    ("ci_security", "*/Jenkinsfile"),
    ("ci_security", "ci/*"),
    ("ci_security", "*/ci/*"),
    ("deployment", "deploy/*"),
    ("deployment", "*/deploy/*"),
    ("deployment", "deployment/*"),
    ("deployment", "*/deployment/*"),
    ("deployment", "deployments/*"),
    ("deployment", "*/deployments/*"),
    ("deployment", "prod/*"),
    ("deployment", "*/prod/*"),
    ("deployment", "*production*"),
    ("deployment", "*/release/*"),
    ("database_migrations", "migrations/*"),
    ("database_migrations", "*/migrations/*"),
    ("database_migrations", "alembic/*"),
    ("database_migrations", "*/alembic/*"),
    # Filename heuristics: a sensitive module does not have to live in a
    # similarly named directory. False positives only route to human review.
    ("authentication", "*auth*.py"),
    ("authentication", "*auth*.js"),
    ("authentication", "*auth*.ts"),
    ("authorization", "*authoriz*.py"),
    ("authorization", "*authoriz*.ts"),
    ("identity_access", "*identity*.py"),
    ("identity_access", "*iam*.py"),
    ("identity_access", "*iam*.ts"),
    ("cryptography", "*crypto*.py"),
    ("cryptography", "*crypto*.ts"),
    ("cryptography", "*keyring*.py"),
    ("payments", "*payment*.py"),
    ("payments", "*payment*.ts"),
    ("ledger", "*ledger*.py"),
    ("ledger", "*ledger*.ts"),
    ("settlement", "*settlement*.py"),
    ("settlement", "*settlement*.ts"),
    ("transactions", "*transaction*.py"),
    ("transactions", "*transaction*.ts"),
    ("billing", "*billing*.py"),
    ("billing", "*billing*.ts"),
    ("fraud", "*fraud*.py"),
    ("fraud", "*fraud*.ts"),
    ("aml", "*money_laundering*.py"),
    ("aml", "*aml*.py"),
    ("kyc", "*kyc*.py"),
    ("audit_logging", "*audit*.py"),
    ("audit_logging", "*audit*.ts"),
    ("retention", "*retention*.py"),
    ("retention", "*retention*.ts"),
    ("privacy", "*privacy*.py"),
    ("pii", "*pii*.py"),
    ("secrets", "*secret*.py"),
    ("secrets", "*secret*.ts"),
    ("deployment", "Dockerfile"),
    ("deployment", "*/Dockerfile"),
    ("deployment", "docker-compose*.yml"),
    ("deployment", "*/docker-compose*.yml"),
    ("infrastructure", "*.tf"),
    ("infrastructure", "*/*.tf"),
)

_CRITICAL_CATEGORIES = frozenset(
    {
        "authentication",
        "authorization",
        "identity_access",
        "cryptography",
        "payments",
        "ledger",
        "settlement",
        "transactions",
        "fraud",
        "aml",
        "secrets",
        "certificates",
        "ci_security",
    }
)

_SKIP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:test|it|describe|context)\.(?:skip|only)\s*\("),
    re.compile(r"(?i)@pytest\.mark\.(?:skip|skipif|xfail)\b"),
    re.compile(r"(?i)\bpytest\.mark\.(?:skip|skipif|xfail)\b"),
    re.compile(r"(?i)\b(?:xit|xdescribe|xcontext)\s*\("),
    re.compile(r"(?i)\b(?:test|it)\.todo\s*\("),
    re.compile(r"(?i)\b(?:this|test)\.skip\s*\("),
    re.compile(r"(?i)\bt\.Skip(?:f|Now)?\s*\("),
    re.compile(r"(?i)\b(?:describe|it|test)\.concurrent\.only\s*\("),
)

_ASSERTION_PATTERN = re.compile(
    r"(?i)(?:\bexpect\s*\(|\bassert(?:Equal|NotEqual|True|False|Is|In|Raises|That)?\b|"
    r"\.should\b|\bassert\s)"
)

_TIMEOUT_PATTERN = re.compile(r"(?i)\b(?:timeout|waitfortimeout|slowmo)\b\s*[:=(]\s*(\d+)")

_TEST_DIR_MARKERS = ("tests/", "__tests__/", "/tests/")
_TEST_SUFFIXES = (
    ".spec.ts",
    ".spec.js",
    ".spec.tsx",
    ".spec.jsx",
    ".test.ts",
    ".test.js",
    ".test.tsx",
    ".test.jsx",
    "_test.py",
    "_test.go",
)


@dataclass(frozen=True, slots=True)
class PatchPolicyResult:
    """Deterministic policy outcome, safe to persist and audit."""

    status: PatchPolicyStatus
    risk_level: RiskLevel
    reasons: tuple[str, ...]
    protected_categories: tuple[str, ...]
    secret_findings: tuple[SecretFinding, ...]

    @property
    def allowed(self) -> bool:
        return self.status is PatchPolicyStatus.ALLOWED


def is_test_path(path: str) -> bool:
    candidate = f"/{path.lower()}"
    basename = path.rsplit("/", 1)[-1].lower()
    return (
        path.lower().startswith("tests/")
        or any(marker in candidate for marker in _TEST_DIR_MARKERS)
        or basename.startswith("test_")
        or any(basename.endswith(suffix) for suffix in _TEST_SUFFIXES)
    )


def _matches(path: str, patterns: tuple[tuple[str, str], ...]) -> tuple[str, ...]:
    candidate = path.lower()
    prefixed = f"/{candidate}"
    return tuple(
        category
        for category, pattern in patterns
        if fnmatchcase(candidate, pattern.lower()) or fnmatchcase(prefixed, pattern.lower())
    )


def _path_allowlisted(path: str, allowlist: tuple[str, ...]) -> bool:
    candidate = path.lower()
    for entry in allowlist:
        normalized = entry.strip().lower()
        if not normalized:
            continue
        if normalized.endswith("/*"):
            prefix = normalized[:-2]
            if candidate == prefix or candidate.startswith(f"{prefix}/"):
                return True
            continue
        if candidate == normalized:
            return True
    return False


def _branch_allowed(branch: str, allowlist: tuple[str, ...]) -> bool:
    for entry in allowlist:
        normalized = entry.strip()
        if not normalized:
            continue
        if normalized.endswith("/*"):
            prefix = normalized[:-2]
            if branch == prefix or branch.startswith(f"{prefix}/"):
                return True
            continue
        if branch == normalized:
            return True
    return False


def _test_weakening(parsed: ParsedDiff, proposal: PatchPlanProposal) -> tuple[str, ...]:
    reasons: list[str] = []
    for file_diff in parsed.files:
        if not is_test_path(file_diff.path):
            continue
        added = file_diff.added_lines
        removed = file_diff.removed_lines

        if any(pattern.search(line) for line in added for pattern in _SKIP_PATTERNS):
            reasons.append(f"test_skipped:{file_diff.path}")

        removed_assertions = sum(1 for line in removed if _ASSERTION_PATTERN.search(line))
        added_assertions = sum(1 for line in added if _ASSERTION_PATTERN.search(line))
        if removed_assertions > added_assertions:
            reasons.append(f"assertions_weakened:{file_diff.path}")

        if not proposal.evidence_ids:
            removed_timeout = max(
                (
                    int(match.group(1))
                    for line in removed
                    for match in _TIMEOUT_PATTERN.finditer(line)
                ),
                default=0,
            )
            added_timeout = max(
                (
                    int(match.group(1))
                    for line in added
                    for match in _TIMEOUT_PATTERN.finditer(line)
                ),
                default=0,
            )
            if added_timeout > removed_timeout and added_timeout > 0:
                reasons.append(f"timeout_increase_without_evidence:{file_diff.path}")
    return tuple(reasons)


def evaluate_patch_policy(
    *,
    parsed: ParsedDiff,
    proposal: PatchPlanProposal,
    base_commit_sha: str,
    expected_base_commit_sha: str,
    repository: str,
    allowed_repositories: tuple[str, ...],
    branch_name: str,
    allowed_branches: tuple[str, ...],
    allowed_patch_paths: tuple[str, ...],
    max_changed_files: int,
    max_changed_lines: int,
    secret_scan_enabled: bool = True,
) -> PatchPolicyResult:
    """Evaluate a fully parsed diff against the release policy."""

    reasons: list[str] = []
    planned_paths = set(proposal.files_allowed_to_change)
    categories: list[str] = []
    risk = proposal.declared_risk_level

    if base_commit_sha.lower() != expected_base_commit_sha.lower():
        reasons.append("base_commit_mismatch")
    if repository not in allowed_repositories:
        reasons.append("repository_not_allowed")
    if not _branch_allowed(branch_name, allowed_branches):
        reasons.append("branch_not_allowed")
    if not allowed_patch_paths:
        reasons.append("patch_path_allowlist_empty")
    if len(parsed.files) > max_changed_files:
        reasons.append("changed_file_limit_exceeded")
    if parsed.lines_added + parsed.lines_removed > max_changed_lines:
        reasons.append("changed_line_limit_exceeded")

    for file_diff in parsed.files:
        path = file_diff.path
        if path not in planned_paths:
            reasons.append(f"file_not_in_plan:{path}")
        if not _path_allowlisted(path, allowed_patch_paths):
            reasons.append(f"path_not_allowlisted:{path}")
        matched = _matches(path, PROTECTED_PATH_RULES)
        for category in matched:
            if category not in categories:
                categories.append(category)
        if is_test_path(path):
            risk = higher_risk(risk, RiskLevel.MEDIUM)
        if file_diff.change_kind is ChangeKind.DELETE and is_test_path(path):
            reasons.append(f"test_deleted:{path}")

    if len(parsed.files) > 1 or parsed.lines_added + parsed.lines_removed > 50:
        risk = higher_risk(risk, RiskLevel.MEDIUM)
    if categories:
        risk = higher_risk(risk, RiskLevel.HIGH)
        if _CRITICAL_CATEGORIES.intersection(categories):
            risk = higher_risk(risk, RiskLevel.CRITICAL)

    reasons.extend(_test_weakening(parsed, proposal))

    findings: tuple[SecretFinding, ...] = ()
    if secret_scan_enabled:
        findings = scan_parsed_diff(parsed)
        for rule in sorted({finding.rule for finding in findings}):
            reasons.append(f"secret_detected:{rule}")
        if findings:
            risk = RiskLevel.CRITICAL

    if reasons:
        status = PatchPolicyStatus.DENIED
    elif categories:
        status = PatchPolicyStatus.REQUIRES_SECURITY_REVIEW
    else:
        status = PatchPolicyStatus.ALLOWED

    return PatchPolicyResult(
        status=status,
        risk_level=risk,
        reasons=tuple(dict.fromkeys(reasons)),
        protected_categories=tuple(categories),
        secret_findings=findings,
    )
