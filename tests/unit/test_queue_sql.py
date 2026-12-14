"""SQL and arithmetic checks that do not need a live PostgreSQL server.

The behaviour itself is covered by ``tests/integration/test_postgres_workflow.py``,
which runs when ``TEST_DATABASE_URL`` is available. These tests keep the
statement shape and retry maths honest in every environment.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy.dialects import postgresql

from test_resolution.adapters.queue.database import (
    _backoff_seconds,
    build_claim_statement,
)


def compile_claim_sql() -> str:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    statement = build_claim_statement(
        now=now,
        lease_expires_at=now + timedelta(seconds=30),
        batch_size=7,
    )
    return str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )


def test_claim_statement_leases_with_skip_locked() -> None:
    sql = compile_claim_sql()
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "LIMIT 7" in sql


def test_claim_statement_increments_attempts_and_returns_lease_data() -> None:
    sql = compile_claim_sql()
    assert "attempts=(queue_jobs.attempts + 1)" in sql
    assert "RETURNING" in sql
    for column in (
        "queue_jobs.id",
        "queue_jobs.execution_id",
        "queue_jobs.stage",
        "queue_jobs.max_attempts",
        "queue_jobs.payload",
    ):
        assert column in sql


def test_claim_statement_covers_pending_and_expired_leases() -> None:
    sql = compile_claim_sql()
    assert "queue_jobs.status = 'pending'" in sql
    assert "queue_jobs.available_at <=" in sql
    assert "queue_jobs.status = 'in_progress'" in sql
    assert "queue_jobs.lease_expires_at <" in sql


def test_backoff_doubles_from_the_base_delay() -> None:
    assert _backoff_seconds(1, 2.0) == 2.0
    assert _backoff_seconds(2, 2.0) == 4.0
    assert _backoff_seconds(3, 2.0) == 8.0


def test_backoff_is_capped() -> None:
    assert _backoff_seconds(1, 0.5) == 0.5
    assert _backoff_seconds(100, 2.0) == 3_600.0
