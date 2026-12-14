"""Deterministic patch policy, risk and secret-scanning tests."""

from __future__ import annotations

from test_resolution.domain.enums import PatchPolicyStatus, RiskLevel
from test_resolution.domain.patch_policy import (
    PatchPolicyResult,
    evaluate_patch_policy,
    is_test_path,
)
from test_resolution.domain.patches import PatchPlanProposal
from test_resolution.domain.unified_diff import parse_unified_diff

BASE_SHA = "0123456789abcdef0123456789abcdef01234567"
REPOSITORY = "bank/example-checkout"


def modify_diff(path: str, removed: str, added: str) -> bytes:
    return (f"--- a/{path}\n+++ b/{path}\n@@ -1,1 +1,1 @@\n-{removed}\n+{added}\n").encode()


def proposal(
    path: str,
    *,
    evidence_ids: tuple[str, ...] = (),
    declared_risk_level: RiskLevel = RiskLevel.LOW,
) -> PatchPlanProposal:
    return PatchPlanProposal(
        files_allowed_to_change=(path,),
        intended_behavior="Keep the checkout total correct.",
        evidence_ids=evidence_ids,
        required_tests=("pytest tests/test_cart.py",),
        declared_risk_level=declared_risk_level,
    )


def evaluate(
    *,
    path: str,
    removed: str = "value = 1",
    added: str = "value = 2",
    plan: PatchPlanProposal | None = None,
    base_commit_sha: str = BASE_SHA,
    repository: str = REPOSITORY,
    allowed_repositories: tuple[str, ...] = (REPOSITORY,),
    branch_name: str = "feature/checkout-fix",
    allowed_branches: tuple[str, ...] = ("main", "feature/*"),
    allowed_paths: tuple[str, ...] = ("src/*", "tests/*"),
    max_files: int = 5,
    max_lines: int = 300,
) -> PatchPolicyResult:
    parsed = parse_unified_diff(modify_diff(path, removed, added))
    return evaluate_patch_policy(
        parsed=parsed,
        proposal=plan or proposal(path),
        base_commit_sha=base_commit_sha,
        expected_base_commit_sha=BASE_SHA,
        repository=repository,
        allowed_repositories=allowed_repositories,
        branch_name=branch_name,
        allowed_branches=allowed_branches,
        allowed_patch_paths=allowed_paths,
        max_changed_files=max_files,
        max_changed_lines=max_lines,
    )


def test_allowlisted_source_change_is_allowed_and_requires_human_review() -> None:
    result = evaluate(path="src/cart.py")

    assert result.status is PatchPolicyStatus.ALLOWED
    assert result.risk_level is RiskLevel.LOW
    assert result.reasons == ()


def test_path_outside_allowlist_and_plan_is_denied() -> None:
    result = evaluate(path="src/cart.py", allowed_paths=("tests/*",))

    assert result.status is PatchPolicyStatus.DENIED
    assert "path_not_allowlisted:src/cart.py" in result.reasons

    outside_plan = evaluate(
        path="src/other.py",
        plan=PatchPlanProposal(
            files_allowed_to_change=("src/cart.py",),
            intended_behavior="Change cart.",
            required_tests=("pytest",),
        ),
    )
    assert outside_plan.status is PatchPolicyStatus.DENIED
    assert "file_not_in_plan:src/other.py" in outside_plan.reasons


def test_empty_allowlist_denies_everything() -> None:
    result = evaluate(path="src/cart.py", allowed_paths=())

    assert result.status is PatchPolicyStatus.DENIED
    assert "patch_path_allowlist_empty" in result.reasons


def test_base_commit_and_repository_must_match() -> None:
    wrong_base = evaluate(path="src/cart.py", base_commit_sha="f" * 40)
    assert "base_commit_mismatch" in wrong_base.reasons

    wrong_repo = evaluate(
        path="src/cart.py",
        repository="other/repo",
        allowed_repositories=(REPOSITORY,),
    )
    assert "repository_not_allowed" in wrong_repo.reasons

    wrong_branch = evaluate(
        path="src/cart.py",
        branch_name="main",
        allowed_branches=("feature/*",),
    )
    assert "branch_not_allowed" in wrong_branch.reasons

    empty_branches = evaluate(
        path="src/cart.py",
        allowed_branches=(),
    )
    assert "branch_not_allowed" in empty_branches.reasons


def test_protected_payment_path_requires_security_review() -> None:
    result = evaluate(path="src/payments/charge.py")

    assert result.status is PatchPolicyStatus.REQUIRES_SECURITY_REVIEW
    assert "payments" in result.protected_categories
    assert result.risk_level is RiskLevel.CRITICAL


def test_protected_audit_path_is_escalated_but_not_critical() -> None:
    result = evaluate(path="src/audit/logger.py")

    assert result.status is PatchPolicyStatus.REQUIRES_SECURITY_REVIEW
    assert "audit_logging" in result.protected_categories
    assert result.risk_level is RiskLevel.HIGH


def test_sensitive_module_names_are_escalated_without_named_directories() -> None:
    auth = evaluate(path="src/auth.py")
    assert auth.status is PatchPolicyStatus.REQUIRES_SECURITY_REVIEW
    assert "authentication" in auth.protected_categories

    payments = evaluate(path="src/payment_service.py")
    assert payments.status is PatchPolicyStatus.REQUIRES_SECURITY_REVIEW
    assert "payments" in payments.protected_categories
    assert payments.risk_level is RiskLevel.CRITICAL

    crypto = evaluate(path="src/crypto_utils.py")
    assert "cryptography" in crypto.protected_categories


def test_added_secret_is_denied_and_never_echoed() -> None:
    result = evaluate(
        path="src/config.py",
        removed="PASSWORD = 'old'",
        added="PASSWORD = 'supersecret123'",
    )

    assert result.status is PatchPolicyStatus.DENIED
    assert "secret_detected:credential_assignment" in result.reasons
    assert result.risk_level is RiskLevel.CRITICAL
    assert result.secret_findings
    assert all(len(finding.match_hash) == 64 for finding in result.secret_findings)
    assert "supersecret123" not in repr(result)


def test_private_key_material_is_denied() -> None:
    result = evaluate(
        path="src/key.py",
        removed="value = 1",
        added="-----BEGIN RSA PRIVATE KEY-----",
    )

    assert "secret_detected:private_key" in result.reasons


def test_skipping_or_weakening_tests_is_denied() -> None:
    skipped = evaluate(
        path="tests/test_cart.py",
        removed="def test_total():",
        added="test.skip('total', () => {});",
    )
    assert "test_skipped:tests/test_cart.py" in skipped.reasons

    weakened = evaluate(
        path="tests/test_cart.py",
        removed="assert total == 3",
        added="pass",
    )
    assert "assertions_weakened:tests/test_cart.py" in weakened.reasons

    deleted = parse_unified_diff(
        b"--- a/tests/test_cart.py\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-assert total == 3\n"
    )
    deleted_result = evaluate_patch_policy(
        parsed=deleted,
        proposal=proposal("tests/test_cart.py"),
        base_commit_sha=BASE_SHA,
        expected_base_commit_sha=BASE_SHA,
        repository=REPOSITORY,
        allowed_repositories=(REPOSITORY,),
        branch_name="feature/checkout-fix",
        allowed_branches=("main", "feature/*"),
        allowed_patch_paths=("src/*", "tests/*"),
        max_changed_files=5,
        max_changed_lines=300,
    )
    assert "test_deleted:tests/test_cart.py" in deleted_result.reasons


def test_timeout_increase_requires_evidence() -> None:
    without_evidence = evaluate(
        path="tests/test_cart.py",
        removed="timeout: 1000,",
        added="timeout: 5000,",
    )
    assert "timeout_increase_without_evidence:tests/test_cart.py" in without_evidence.reasons

    with_evidence = evaluate(
        path="tests/test_cart.py",
        removed="timeout: 1000,",
        added="timeout: 5000,",
        plan=proposal("tests/test_cart.py", evidence_ids=("evidence-1",)),
    )
    assert with_evidence.status is PatchPolicyStatus.ALLOWED


def test_limits_and_declared_risk_are_enforced() -> None:
    denied = evaluate(path="src/cart.py", max_files=0)
    assert "changed_file_limit_exceeded" in denied.reasons

    denied_lines = evaluate(path="src/cart.py", max_lines=0)
    assert "changed_line_limit_exceeded" in denied_lines.reasons

    declared = evaluate(
        path="src/cart.py",
        plan=proposal("src/cart.py", declared_risk_level=RiskLevel.HIGH),
    )
    assert declared.risk_level is RiskLevel.HIGH


def test_test_path_detection_covers_common_layouts() -> None:
    assert is_test_path("tests/test_cart.py")
    assert is_test_path("web/e2e/checkout.spec.ts")
    assert is_test_path("service/checkout_test.py")
    assert not is_test_path("src/cart.py")
