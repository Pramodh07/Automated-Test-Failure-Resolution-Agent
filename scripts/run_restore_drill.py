"""Run a controlled restore drill against a disposable database.

The drill does not decide *what* to restore: an operator restores the object
archive and hands this script the dump, manifest and object root. The script
then executes the fixed :data:`test_resolution.operations.backup.RESTORE_SEQUENCE`
with fixed argv-only commands, verifies the restored state against the manifest,
applies migrations and checks the database is reachable.

Safety properties:

* the target URL must look disposable, and ``--confirm-disposable`` is mandatory;
* the dump and object store must match the manifest before migrations run;
* no shell is used, no command string is built from user input;
* writers are only resumed after every earlier step succeeded.

Nothing in production is touched by the automated test suite: the orchestration
is unit-tested with fakes and this CLI is exercised in the CI PostgreSQL job.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlparse

import asyncpg  # type: ignore[import-untyped]

from test_resolution.operations.backup import BackupManifest, verify_manifest
from test_resolution.operations.restore import (
    RestoreDrill,
    RestoreDrillError,
    RestoreTargets,
    assert_disposable_database_url,
    render_report,
)


class OperatorRestoreTargets(RestoreTargets):
    """Restore actions that only ever run against a disposable target."""

    def __init__(
        self,
        *,
        database_url: str,
        dump: Path,
        manifest: BackupManifest,
        object_root: Path,
        snapshot_dir: Path,
        pg_restore: str,
        dry_run: bool,
    ) -> None:
        self._database_url = database_url
        self._dump = dump
        self._manifest = manifest
        self._object_root = object_root
        self._snapshot_dir = snapshot_dir
        self._pg_restore = pg_restore
        self._dry_run = dry_run
        self._verified = False

    def _libpq_url(self) -> str:
        parsed = urlparse(self._database_url)
        host = parsed.hostname or "localhost"
        port = f":{parsed.port}" if parsed.port else ""
        database = parsed.path.lstrip("/")
        return f"postgresql://{host}{port}/{quote(database, safe='')}"

    def _connection(self) -> dict[str, object]:
        parsed = urlparse(self._database_url)
        options: dict[str, object] = {
            "host": parsed.hostname or "localhost",
            "database": parsed.path.lstrip("/"),
        }
        if parsed.port:
            options["port"] = parsed.port
        if parsed.username:
            options["user"] = parsed.username
        if parsed.password:
            options["password"] = parsed.password
        return options

    def _environment(self) -> dict[str, str]:
        env = dict(os.environ)
        parsed = urlparse(self._database_url)
        if parsed.password:
            env["PGPASSWORD"] = parsed.password
        if parsed.username:
            env["PGUSER"] = parsed.username
        env["DATABASE_URL"] = self._database_url
        return env

    async def freeze_writers(self) -> None:
        sys.stdout.write("step: freeze-writers (operator must have scaled writers to zero)\n")

    async def snapshot_current_state(self) -> None:
        digest = hashlib.sha256(self._dump.read_bytes()).hexdigest()
        record = {
            "drill_started_at": datetime.now(UTC).isoformat(),
            "database_url": self._libpq_url(),
            "dump": str(self._dump),
            "dump_sha256": digest,
            "manifest_digest": self._manifest.digest(),
        }
        self._snapshot_dir.mkdir(parents=True, exist_ok=True)
        target = self._snapshot_dir / "restore-drill-start.json"
        target.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        sys.stdout.write(f"step: snapshot-current-state ({target})\n")

    async def restore_postgres(self) -> None:
        if self._dry_run:
            sys.stdout.write("step: restore-postgres (dry run, skipped)\n")
            return
        argv = [
            self._pg_restore,
            "--clean",
            "--if-exists",
            "--no-owner",
            "--dbname",
            self._libpq_url(),
            str(self._dump),
        ]
        result = await asyncio.to_thread(subprocess.run, argv, env=self._environment(), check=False)
        if result.returncode != 0:
            msg = f"pg_restore exited with status {result.returncode}"
            raise RestoreDrillError(msg)
        sys.stdout.write("step: restore-postgres\n")

    async def restore_object_store(self) -> None:
        if self._dry_run:
            sys.stdout.write("step: restore-object-store (dry run, skipped)\n")
            return
        verification = verify_manifest(
            manifest=self._manifest,
            database_dump_path=self._dump,
            object_root=self._object_root,
        )
        self._verified = True
        sys.stdout.write(
            "step: restore-object-store "
            f"(objects={verification.verified_objects} bytes={verification.verified_bytes})\n"
        )

    async def verify_manifest(self) -> None:
        if self._dry_run:
            sys.stdout.write("step: verify-manifest (dry run, skipped)\n")
            return
        if not self._verified:
            verify_manifest(
                manifest=self._manifest,
                database_dump_path=self._dump,
                object_root=self._object_root,
            )
            self._verified = True
        sys.stdout.write("step: verify-manifest\n")

    async def run_migrations(self) -> None:
        if self._dry_run:
            sys.stdout.write("step: run-migrations (dry run, skipped)\n")
            return
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            env=self._environment(),
            check=False,
        )
        if result.returncode != 0:
            msg = f"alembic upgrade head exited with status {result.returncode}"
            raise RestoreDrillError(msg)
        sys.stdout.write("step: run-migrations\n")

    async def resume_workers(self) -> None:
        sys.stdout.write("step: resume-workers (operator restarts writers after review)\n")

    async def verify_health(self) -> None:
        if self._dry_run:
            sys.stdout.write("step: verify-health (dry run, skipped)\n")
            return
        connection = await asyncpg.connect(**self._connection())
        try:
            value = await connection.fetchval("select 1")
            if value != 1:
                msg = "restored database did not answer a health query"
                raise RestoreDrillError(msg)
        finally:
            await connection.close()
        sys.stdout.write("step: verify-health\n")


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", required=True, help="disposable database URL")
    parser.add_argument("--dump", required=True, type=Path, help="pg_dump custom-format file")
    parser.add_argument("--manifest", required=True, type=Path, help="backup manifest JSON")
    parser.add_argument("--object-root", required=True, type=Path, help="restored object root")
    parser.add_argument("--snapshot-dir", required=True, type=Path, help="pre-drill state record")
    parser.add_argument("--pg-restore", default="pg_restore", help="pg_restore executable")
    parser.add_argument(
        "--confirm-disposable",
        action="store_true",
        help="attest that the target database is disposable",
    )
    parser.add_argument(
        "--allow-production-names",
        action="store_true",
        help="allow production-looking names under a written exception",
    )
    parser.add_argument("--dry-run", action="store_true", help="validate input without restoring")
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace) -> int:
    if not args.confirm_disposable:
        sys.stderr.write("refusing to run without --confirm-disposable\n")
        return 2
    try:
        assert_disposable_database_url(
            args.database_url,
            allow_production_names=bool(args.allow_production_names),
        )
    except RestoreDrillError as exc:
        sys.stderr.write(f"restore drill refused: {exc}\n")
        return 2
    if not args.dump.is_file():
        sys.stderr.write(f"dump does not exist: {args.dump}\n")
        return 2
    if not args.manifest.is_file():
        sys.stderr.write(f"manifest does not exist: {args.manifest}\n")
        return 2
    if not args.object_root.is_dir():
        sys.stderr.write(f"object root does not exist: {args.object_root}\n")
        return 2

    manifest = BackupManifest.model_validate_json(args.manifest.read_text(encoding="utf-8"))
    drill = RestoreDrill(
        targets=OperatorRestoreTargets(
            database_url=args.database_url,
            dump=args.dump,
            manifest=manifest,
            object_root=args.object_root,
            snapshot_dir=args.snapshot_dir,
            pg_restore=args.pg_restore,
            dry_run=bool(args.dry_run),
        )
    )
    report = await drill.run()
    sys.stdout.write(render_report(report) + "\n")
    return 0 if report.success else 1


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_run(_parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
