"""Ordered restore-drill orchestration.

The drill exists to prove a backup can actually be restored, not merely that a
file exists. Steps run in the fixed order from :data:`RESTORE_SEQUENCE`, stop at
the first failure and never continue against a partially restored system.

The orchestration is deliberately free of subprocess and cloud calls: operators
wire the real actions in a script, tests inject deterministic fakes, and the
same order is used by the runbooks and the CI PostgreSQL drill.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlparse

from test_resolution.operations.backup import RESTORE_SEQUENCE


class RestoreDrillError(Exception):
    """A restore drill is unsafe to start or produced an invalid outcome."""


@dataclass(frozen=True, slots=True)
class RestoreDrillReport:
    """Immutable evidence of one restore drill."""

    success: bool
    completed_steps: tuple[str, ...]
    failed_step: str | None
    error_type: str | None
    error_detail: str | None
    started_at: datetime
    finished_at: datetime


def assert_disposable_database_url(
    database_url: str,
    *,
    allow_production_names: bool = False,
) -> None:
    """Refuse an obviously production-looking restore target.

    This is a guard rail, not the primary control: the operator still has to
    confirm the target is disposable and the runbook still requires a change
    record. It catches the most common mistake, restoring over the production
    database because a shell variable was not overridden.
    """

    parsed = urlparse(database_url)
    if parsed.scheme != "postgresql+asyncpg":
        msg = "restore target must use the postgresql+asyncpg driver"
        raise RestoreDrillError(msg)
    if not parsed.hostname or not parsed.path or parsed.path == "/":
        msg = "restore target must include a host and database name"
        raise RestoreDrillError(msg)
    if allow_production_names:
        return
    database = parsed.path.lstrip("/").lower()
    host = parsed.hostname.lower()
    forbidden = ("prod", "production", "live", "primary")
    if any(marker in database for marker in forbidden) or any(
        marker in host for marker in forbidden
    ):
        msg = (
            "restore target looks like a production database; use a disposable "
            "database or pass allow_production_names with a written exception"
        )
        raise RestoreDrillError(msg)


class RestoreTargets:
    """Actions the drill invokes. Implementations live in operations scripts."""

    async def freeze_writers(self) -> None:
        raise NotImplementedError

    async def snapshot_current_state(self) -> None:
        raise NotImplementedError

    async def restore_postgres(self) -> None:
        raise NotImplementedError

    async def restore_object_store(self) -> None:
        raise NotImplementedError

    async def verify_manifest(self) -> None:
        raise NotImplementedError

    async def run_migrations(self) -> None:
        raise NotImplementedError

    async def resume_workers(self) -> None:
        raise NotImplementedError

    async def verify_health(self) -> None:
        raise NotImplementedError


class RestoreDrill:
    """Run the fixed restore sequence and preserve the first failure."""

    def __init__(
        self,
        *,
        targets: RestoreTargets,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._targets = targets
        self._clock = clock or (lambda: datetime.now(UTC))

    def _actions(self) -> dict[str, Callable[[], Awaitable[None]]]:
        targets = self._targets
        return {
            "freeze-writers": targets.freeze_writers,
            "snapshot-current-state": targets.snapshot_current_state,
            "restore-postgres": targets.restore_postgres,
            "restore-object-store": targets.restore_object_store,
            "verify-manifest": targets.verify_manifest,
            "run-migrations": targets.run_migrations,
            "resume-workers": targets.resume_workers,
            "verify-health": targets.verify_health,
        }

    async def run(self) -> RestoreDrillReport:
        started = self._clock()
        completed: list[str] = []
        actions = self._actions()
        for step in RESTORE_SEQUENCE:
            action = actions.get(step)
            if action is None:
                msg = f"restore drill has no action for step: {step}"
                raise RestoreDrillError(msg)
            try:
                await action()
            except Exception as exc:  # the drill records, it does not retry
                return RestoreDrillReport(
                    success=False,
                    completed_steps=tuple(completed),
                    failed_step=step,
                    error_type=type(exc).__name__,
                    error_detail=str(exc)[:500],
                    started_at=started,
                    finished_at=self._clock(),
                )
            completed.append(step)
        return RestoreDrillReport(
            success=True,
            completed_steps=tuple(completed),
            failed_step=None,
            error_type=None,
            error_detail=None,
            started_at=started,
            finished_at=self._clock(),
        )


def render_report(report: RestoreDrillReport) -> str:
    """Render an operator-readable summary."""

    duration = max((report.finished_at - report.started_at).total_seconds(), 0.0)
    if report.success:
        return f"restore drill PASSED in {duration:.2f}s; steps={len(report.completed_steps)}"
    return (
        f"restore drill FAILED at '{report.failed_step}' after "
        f"{len(report.completed_steps)} step(s) in {duration:.2f}s; "
        f"error={report.error_type}: {report.error_detail}"
    )
