"""Offline migration tests.

These tests render the PostgreSQL DDL without a live database, which is how CI
validates that the schema is complete and syntactically valid before a managed
migration window. A live PostgreSQL upgrade test runs in the deployment
pipeline where a database is available.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from test_resolution.config.settings import get_settings

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def alembic_config(monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+asyncpg://app:app@localhost:5432/test_agent",
    )
    get_settings.cache_clear()
    return Config(str(PROJECT_ROOT / "alembic.ini"))


@pytest.mark.parametrize(
    "expected_fragment",
    [
        "CREATE TABLE executions",
        "CREATE TABLE failure_events",
        "CREATE TABLE evidence",
        "CREATE TABLE agent_steps",
        "CREATE TABLE tool_invocations",
        "CREATE TABLE patches",
        "CREATE TABLE validation_runs",
        "CREATE TABLE pull_requests",
        "CREATE TABLE audit_events",
        "CREATE TABLE queue_jobs",
        "pr_reference",
        "uq_executions_event_id",
        "ix_evidence_expires_at",
        "ix_evidence_execution_created_at",
        "uq_evidence_execution_kind_content_hash",
        "failure_signature",
        "source_reference",
        "size_bytes",
        "ix_queue_jobs_status_available_at",
        "ck_executions_confidence_range",
        "llm_call_count",
        "llm_cost_usd",
        "mcp_call_count",
        "actor_id",
        "response_hash",
        "output_bytes",
        "classify_failure",
        "investigate",
        "plan_json",
        "protected_categories",
        "sandbox_reference",
        "base_tree_hash",
        "cleaned_up_at",
        "ix_patches_diff_hash",
        "uq_validation_runs_patch_suite_attempt",
        "ix_validation_runs_patch_attempt",
        "head_branch",
        "body_hash",
        "uq_pull_requests_provider_repository_head_branch",
    ],
)
def test_upgrade_renders_expected_schema(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    expected_fragment: str,
) -> None:
    config = alembic_config(monkeypatch)
    command.upgrade(config, "head", sql=True)
    sql = capsys.readouterr().out

    assert expected_fragment in sql
    assert "CREATE TYPE" not in sql
    get_settings.cache_clear()


def test_upgrade_installs_append_only_audit_trigger(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = alembic_config(monkeypatch)
    command.upgrade(config, "head", sql=True)
    sql = capsys.readouterr().out

    assert "CREATE OR REPLACE FUNCTION prevent_audit_event_mutation()" in sql
    assert "CREATE TRIGGER audit_events_append_only" in sql
    assert "BEFORE UPDATE OR DELETE ON audit_events" in sql
    get_settings.cache_clear()


def test_downgrade_removes_every_table(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = alembic_config(monkeypatch)
    command.downgrade(config, "head:base", sql=True)
    sql = capsys.readouterr().out

    for table in (
        "queue_jobs",
        "pull_requests",
        "validation_runs",
        "patches",
        "tool_invocations",
        "agent_steps",
        "evidence",
        "failure_events",
        "audit_events",
        "executions",
    ):
        assert f"DROP TABLE {table}" in sql
    assert "DROP TRIGGER IF EXISTS audit_events_append_only ON audit_events" in sql
    assert "DROP COLUMN failure_signature" in sql
    assert "DROP COLUMN source_reference" in sql
    assert "DROP COLUMN llm_call_count" in sql
    assert "DROP COLUMN llm_cost_usd" in sql
    assert "DROP COLUMN mcp_call_count" in sql
    assert "DROP COLUMN response_hash" in sql
    assert "DROP COLUMN protected_categories" in sql
    assert "DROP COLUMN sandbox_reference" in sql
    assert "DROP COLUMN cleaned_up_at" in sql
    get_settings.cache_clear()
