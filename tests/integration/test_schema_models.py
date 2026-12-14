"""Schema model smoke tests: metadata is complete and PostgreSQL-compilable."""

from __future__ import annotations

import pytest
from sqlalchemy import UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from test_resolution.adapters.database import models  # noqa: F401  (register tables)
from test_resolution.adapters.database.base import Base

EXPECTED_TABLES = {
    "executions",
    "failure_events",
    "evidence",
    "agent_steps",
    "tool_invocations",
    "patches",
    "validation_runs",
    "pull_requests",
    "audit_events",
    "queue_jobs",
}


def test_all_specified_tables_are_registered() -> None:
    assert set(Base.metadata.tables) == EXPECTED_TABLES


@pytest.mark.parametrize("table_name", sorted(EXPECTED_TABLES))
def test_model_ddl_compiles_for_postgresql(table_name: str) -> None:
    ddl = str(CreateTable(Base.metadata.tables[table_name]).compile(dialect=postgresql.dialect()))
    assert f"CREATE TABLE {table_name}" in ddl
    assert "CONSTRAINT" in ddl


def test_audit_table_has_hash_chain_columns() -> None:
    columns = Base.metadata.tables["audit_events"].columns
    assert "previous_event_hash" in columns
    assert "event_hash" in columns


def test_queue_table_is_durable_and_unique_per_idempotency_key() -> None:
    table = Base.metadata.tables["queue_jobs"]
    assert "available_at" in table.columns
    assert "lease_expires_at" in table.columns
    assert "attempts" in table.columns
    unique_constraints = {
        constraint.name
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    assert "uq_queue_jobs_idempotency_key" in unique_constraints


def test_execution_has_pr_reference_column() -> None:
    assert "pr_reference" in Base.metadata.tables["executions"].columns


def test_execution_tracks_llm_budgets() -> None:
    columns = Base.metadata.tables["executions"].columns
    assert "llm_call_count" in columns
    assert "llm_cost_usd" in columns
    assert "mcp_call_count" in columns


def test_tool_invocations_are_bounded_and_attributable() -> None:
    columns = Base.metadata.tables["tool_invocations"].columns
    assert "actor_id" in columns
    assert "arguments_hash" in columns
    assert "authorization_decision" in columns
    assert "response_hash" in columns
    assert "output_bytes" in columns
    assert "truncated" in columns


def test_patches_record_plan_risk_and_sandbox_lifecycle() -> None:
    columns = Base.metadata.tables["patches"].columns
    assert "plan_json" in columns
    assert "risk_level" in columns
    assert "protected_categories" in columns
    assert "policy_reasons" in columns
    assert "changed_files" in columns
    assert "lines_added" in columns
    assert "lines_removed" in columns
    assert "sandbox_reference" in columns
    assert "base_tree_hash" in columns
    assert "applied_at" in columns
    assert "cleaned_up_at" in columns
