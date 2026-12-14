"""Unit tests for startup configuration and fail-closed validation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from test_resolution.config.settings import AppEnvironment, Settings, get_settings


def make_settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[arg-type]


def production_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "app_env": "production",
        "llm_provider": "openai",
        "llm_model": "bank-approved-model",
        "llm_api_key": "production-llm-key",
        "git_provider": "github",
        "git_api_token": "production-git-token",
        "ci_webhook_secret": "production-webhook-secret",
        "api_auth_token": "production-api-token",
        "api_evidence_read_token": "production-evidence-token",
        "git_allowed_repositories": "bank/repo",
        "git_allowed_branches": "main,release/*",
        "otel_traces_exporter": "otlp",
        "otel_exporter_otlp_endpoint": "https://otel-collector.example.com:4318",
    }
    values.update(overrides)
    return make_settings(**values)


def test_defaults_are_development_safe() -> None:
    settings = make_settings()
    assert settings.app_env is AppEnvironment.LOCAL
    assert settings.redaction_enabled is True
    assert settings.patch_creation_enabled is False
    assert settings.pr_creation_enabled is False
    assert settings.mcp_enabled is False
    assert settings.json_logs is False
    assert settings.api_docs_enabled is True
    assert settings.mcp_allowed_server_names == ()
    assert settings.webhook_configured is False
    assert settings.api_auth_token.get_secret_value() == ""


def test_environment_variables_override_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    monkeypatch.setenv("MAX_PATCH_FILES", "2")
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.app_env is AppEnvironment.TEST
        assert settings.log_level.value == "WARNING"
        assert settings.max_patch_files == 2
    finally:
        get_settings.cache_clear()


def test_sqlite_database_url_is_rejected() -> None:
    with pytest.raises(ValidationError, match="postgresql\\+asyncpg"):
        make_settings(database_url="sqlite+aiosqlite:///./local.db")


def test_database_url_requires_host_and_database() -> None:
    with pytest.raises(ValidationError):
        make_settings(database_url="postgresql+asyncpg://app:app@/test")


def test_production_requires_redaction() -> None:
    with pytest.raises(ValidationError, match="REDACTION_ENABLED"):
        production_settings(redaction_enabled=False)


def test_production_rejects_mock_providers() -> None:
    with pytest.raises(ValidationError, match="mock LLM"):
        production_settings(llm_provider="mock")
    with pytest.raises(ValidationError, match="mock git"):
        production_settings(git_provider="mock")


def test_production_requires_webhook_secret() -> None:
    with pytest.raises(ValidationError, match="CI_WEBHOOK_SECRET"):
        production_settings(ci_webhook_secret="")


def test_production_requires_repository_allowlist() -> None:
    with pytest.raises(ValidationError, match="GIT_ALLOWED_REPOSITORIES"):
        production_settings(git_allowed_repositories="")


def test_production_requires_api_token() -> None:
    with pytest.raises(ValidationError, match="API_AUTH_TOKEN"):
        production_settings(api_auth_token="")


def test_production_requires_branch_allowlist() -> None:
    with pytest.raises(ValidationError, match="GIT_ALLOWED_BRANCHES"):
        production_settings(git_allowed_branches="")


def test_production_requires_a_separate_evidence_reader_token() -> None:
    with pytest.raises(ValidationError, match="API_EVIDENCE_READ_TOKEN"):
        production_settings(api_evidence_read_token="")
    with pytest.raises(ValidationError, match="separate"):
        production_settings(api_evidence_read_token="production-api-token")


def test_openai_provider_requires_an_api_key() -> None:
    with pytest.raises(ValidationError, match="LLM_API_KEY"):
        make_settings(llm_provider="openai", llm_api_key="")


def test_azure_provider_fails_closed() -> None:
    with pytest.raises(ValidationError, match="Azure adapter"):
        make_settings(
            llm_provider="azure_openai",
            llm_api_key="unused",
        )


@pytest.mark.parametrize(
    "base_url",
    [
        "ftp://api.example.com/v1",
        "https://user:pass@api.example.com/v1",
        "https://api.example.com/v1?token=secret",
        "not-a-url",
    ],
)
def test_llm_base_url_rejects_unsafe_values(base_url: str) -> None:
    with pytest.raises(ValidationError, match="LLM_BASE_URL"):
        make_settings(llm_base_url=base_url)


def test_production_requires_https_for_the_llm_base_url() -> None:
    with pytest.raises(ValidationError, match="https"):
        production_settings(llm_base_url="http://api.example.com/v1")


def test_llm_evidence_budget_must_fit_the_prompt_budget() -> None:
    with pytest.raises(ValidationError, match="LLM_MAX_EVIDENCE_CHARS_TOTAL"):
        make_settings(llm_max_evidence_chars_total=100_000, llm_max_prompt_chars=60_000)


def test_unimplemented_queue_backend_fails_closed() -> None:
    with pytest.raises(ValidationError, match="QUEUE_BACKEND"):
        make_settings(queue_backend="sqs")


def test_unimplemented_object_storage_backend_fails_closed() -> None:
    with pytest.raises(ValidationError, match="OBJECT_STORAGE_BACKEND"):
        make_settings(object_storage_backend="s3")


def test_evidence_budget_must_cover_a_single_artifact() -> None:
    with pytest.raises(ValidationError, match="MAX_EVIDENCE_BYTES_PER_EXECUTION"):
        make_settings(max_evidence_bytes=100, max_evidence_bytes_per_execution=50)


def test_storage_roots_must_be_usable_paths() -> None:
    with pytest.raises(ValidationError, match="storage roots"):
        make_settings(object_storage_root=" ")
    with pytest.raises(ValidationError, match="storage roots"):
        make_settings(artifact_source_root="\x00bad")


def test_tool_roots_must_be_usable_paths() -> None:
    with pytest.raises(ValidationError, match="tool roots"):
        make_settings(runbook_root=" ")
    with pytest.raises(ValidationError, match="tool roots"):
        make_settings(repository_workspace_root="\x00bad")


def test_mcp_backend_is_restricted_to_the_local_adapter() -> None:
    with pytest.raises(ValidationError):
        make_settings(mcp_client_backend="remote")


@pytest.mark.parametrize(
    "overrides",
    [
        {"mcp_timeout_seconds": 0},
        {"mcp_max_response_bytes": 999},
        {"mcp_max_records": 0},
        {"mcp_retry_attempts": -1},
        {"mcp_retry_attempts": 6},
        {"mcp_retry_base_seconds": -1},
        {"max_mcp_calls_per_execution": -1},
    ],
)
def test_mcp_limits_are_bounded(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make_settings(**overrides)


@pytest.mark.parametrize(
    "value",
    ["*", "feature/*/nested", "feature/../main", "bad branch", "release/"],
)
def test_branch_allowlist_rejects_unsafe_entries(value: str) -> None:
    with pytest.raises(ValidationError, match="branch allowlist"):
        make_settings(git_allowed_branches=value)


def test_branch_allowlist_accepts_exact_and_prefix_entries() -> None:
    settings = make_settings(git_allowed_branches="main,release/*")
    assert settings.git_allowed_branches_list == ("main", "release/*")


def test_valid_production_configuration_is_accepted() -> None:
    settings = production_settings()
    assert settings.is_production is True
    assert settings.json_logs is True
    assert settings.api_docs_enabled is False
    assert settings.webhook_configured is True


def test_pr_creation_requires_patch_creation() -> None:
    with pytest.raises(ValidationError, match="PATCH_CREATION_ENABLED"):
        make_settings(pr_creation_enabled=True, git_allowed_repositories="bank/repo")


def test_pr_creation_requires_git_allowlist(tmp_path: Path) -> None:
    suites = [
        {"name": "unit", "argv": ["pytest", "tests"], "gate": "unit_tests"},
        {
            "name": "failing",
            "argv": ["pytest", "tests/test_x.py"],
            "gate": "previously_failing_test",
        },
        {"name": "regression", "argv": ["pytest", "tests/regression"], "gate": "regression"},
        {"name": "security", "argv": ["pytest", "tests/security"], "gate": "security"},
    ]
    with pytest.raises(ValidationError, match="GIT_ALLOWED_REPOSITORIES"):
        make_settings(
            pr_creation_enabled=True,
            patch_creation_enabled=True,
            patch_allowed_paths="src/*",
            validation_enabled=True,
            validation_suites=json.dumps(suites),
            repository_workspace_root=str(tmp_path),
        )


def test_mcp_requires_explicit_allowlist() -> None:
    with pytest.raises(ValidationError, match="MCP_ALLOWED_SERVERS"):
        make_settings(mcp_enabled=True)


def test_allowlists_are_parsed_and_trimmed() -> None:
    settings = make_settings(
        mcp_enabled=True,
        mcp_allowed_servers="playwright, repo, ",
        git_allowed_repositories="bank/repo, bank/second-repo",
    )
    assert settings.mcp_allowed_server_names == ("playwright", "repo")
    assert settings.git_allowed_repositories_list == ("bank/repo", "bank/second-repo")


@pytest.mark.parametrize("bad_value", ["https://evil.example", "bad value", "a/b"])
def test_allowlists_reject_unsafe_entries(bad_value: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(mcp_allowed_servers=bad_value)


@pytest.mark.parametrize(
    "field_name",
    [
        "llm_max_calls_per_execution",
        "llm_timeout_seconds",
        "max_workflow_duration_seconds",
        "max_evidence_bytes",
    ],
)
def test_budgets_must_be_positive(field_name: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(**{field_name: 0})


def test_worker_metrics_requires_observability_and_metrics() -> None:
    with pytest.raises(ValidationError, match="WORKER_METRICS_ENABLED"):
        make_settings(worker_metrics_enabled=True, metrics_enabled=False)
    with pytest.raises(ValidationError, match="WORKER_METRICS_ENABLED"):
        make_settings(worker_metrics_enabled=True, observability_enabled=False)


def test_worker_metrics_host_must_not_be_blank() -> None:
    with pytest.raises(ValidationError, match="WORKER_METRICS_HOST"):
        make_settings(worker_metrics_enabled=True, worker_metrics_host=" ")


def test_worker_metrics_port_is_bounded() -> None:
    with pytest.raises(ValidationError):
        make_settings(worker_metrics_port=0)
    with pytest.raises(ValidationError):
        make_settings(worker_metrics_port=70_000)


@pytest.mark.parametrize(
    "overrides",
    [
        {"patch_creation_enabled": True},
        {"pr_creation_enabled": True},
        {"human_decisions_enabled": True},
        {"validation_enabled": True},
    ],
)
def test_shadow_mode_forbids_mutating_capabilities(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="SHADOW_MODE_ENABLED"):
        make_settings(shadow_mode_enabled=True, **overrides)


def test_shadow_mode_is_accepted_with_read_only_capabilities() -> None:
    settings = make_settings(shadow_mode_enabled=True)

    assert settings.shadow_mode_enabled is True
    assert settings.patch_creation_enabled is False
