"""Restore drill: ordering, fail-fast behaviour and production-target guards."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from test_resolution.operations.backup import RESTORE_SEQUENCE
from test_resolution.operations.restore import (
    RestoreDrill,
    RestoreDrillError,
    RestoreTargets,
    assert_disposable_database_url,
    render_report,
)

CLOCK = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


class FakeTargets(RestoreTargets):
    def __init__(self, fail_at: str | None = None) -> None:
        self.fail_at = fail_at
        self.calls: list[str] = []

    async def _step(self, name: str) -> None:
        self.calls.append(name)
        if self.fail_at == name:
            raise RuntimeError(f"{name} exploded")

    async def freeze_writers(self) -> None:
        await self._step("freeze-writers")

    async def snapshot_current_state(self) -> None:
        await self._step("snapshot-current-state")

    async def restore_postgres(self) -> None:
        await self._step("restore-postgres")

    async def restore_object_store(self) -> None:
        await self._step("restore-object-store")

    async def verify_manifest(self) -> None:
        await self._step("verify-manifest")

    async def run_migrations(self) -> None:
        await self._step("run-migrations")

    async def resume_workers(self) -> None:
        await self._step("resume-workers")

    async def verify_health(self) -> None:
        await self._step("verify-health")


async def test_drill_runs_the_fixed_sequence_to_completion() -> None:
    targets = FakeTargets()

    report = await RestoreDrill(targets=targets, clock=lambda: CLOCK).run()

    assert report.success is True
    assert report.completed_steps == RESTORE_SEQUENCE
    assert targets.calls == list(RESTORE_SEQUENCE)
    assert report.failed_step is None


async def test_drill_stops_at_the_first_failure() -> None:
    targets = FakeTargets(fail_at="restore-object-store")

    report = await RestoreDrill(targets=targets, clock=lambda: CLOCK).run()

    assert report.success is False
    assert report.failed_step == "restore-object-store"
    assert report.error_type == "RuntimeError"
    assert "exploded" in (report.error_detail or "")
    assert report.completed_steps == (
        "freeze-writers",
        "snapshot-current-state",
        "restore-postgres",
    )
    assert targets.calls == [
        "freeze-writers",
        "snapshot-current-state",
        "restore-postgres",
        "restore-object-store",
    ]


async def test_drill_failing_at_the_first_step_completes_nothing() -> None:
    targets = FakeTargets(fail_at="freeze-writers")

    report = await RestoreDrill(targets=targets, clock=lambda: CLOCK).run()

    assert report.completed_steps == ()
    assert report.failed_step == "freeze-writers"


def test_production_looking_targets_are_refused() -> None:
    for url in (
        "postgresql+asyncpg://app:secret@db.prod.example/test_agent",
        "postgresql+asyncpg://app:secret@db.example/production",
        "postgresql+asyncpg://app:secret@db.example/live_agent",
        "postgresql+asyncpg://app:secret@primary.example/test_agent",
    ):
        with pytest.raises(RestoreDrillError, match="production"):
            assert_disposable_database_url(url)


def test_disposable_target_is_accepted() -> None:
    assert_disposable_database_url(
        "postgresql+asyncpg://app:secret@localhost:5432/test_agent_restore"
    )


def test_production_guard_can_be_overridden_with_an_exception() -> None:
    assert_disposable_database_url(
        "postgresql+asyncpg://app:secret@db.prod.example/test_agent",
        allow_production_names=True,
    )


def test_restore_target_requires_the_asyncpg_driver() -> None:
    with pytest.raises(RestoreDrillError, match="postgresql"):
        assert_disposable_database_url("postgresql://app:secret@localhost/test")


def test_restore_target_requires_a_database_name() -> None:
    with pytest.raises(RestoreDrillError, match="database name"):
        assert_disposable_database_url("postgresql+asyncpg://app:secret@localhost/")


async def test_reports_render_success_and_failure() -> None:
    passed = await RestoreDrill(targets=FakeTargets(), clock=lambda: CLOCK).run()
    failed = await RestoreDrill(
        targets=FakeTargets(fail_at="verify-manifest"),
        clock=lambda: CLOCK,
    ).run()

    assert "PASSED" in render_report(passed)
    assert "FAILED at 'verify-manifest'" in render_report(failed)
