"""Export committed audit events to an approved SIEM or append-only JSONL file.

This is an operator job, not part of the API or worker. It reads PostgreSQL
audit rows, builds hash-chained batches and advances a durable checkpoint only
after the destination accepts a batch. Run it from a scheduler with the same
credential scope as the purge job.

Examples::

    uv run python scripts/export_audit_events.py \\
        --checkpoint var/audit-export/checkpoint.json \\
        --jsonl-out var/audit-export/audit.jsonl \\
        --confirm

    uv run python scripts/export_audit_events.py \\
        --checkpoint var/audit-export/checkpoint.json \\
        --confirm
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from test_resolution.adapters.database.audit_export import SqlAlchemyAuditExportSource
from test_resolution.adapters.database.engine import Database
from test_resolution.config.settings import Settings
from test_resolution.operations.audit_export import (
    AuditExportError,
    HttpAuditExportSink,
    JsonCheckpointStore,
    JsonlAuditExportSink,
    export_pending,
    render_run,
)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--jsonl-out", type=Path, default=None)
    parser.add_argument("--endpoint", default=None)
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--batch-size", type=int, default=None)
    parser.add_argument("--max-batches", type=int, default=None)
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="required: confirms this is an approved operator run",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate configuration and print the destination without writing",
    )
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace) -> int:
    settings = Settings()
    if args.database_url:
        settings = settings.model_copy(update={"database_url": args.database_url})
    endpoint = args.endpoint or settings.audit_export_endpoint
    if bool(args.jsonl_out) == bool(endpoint):
        sys.stderr.write("choose exactly one destination: --jsonl-out or --endpoint\n")
        return 2
    if not args.confirm and not args.dry_run:
        sys.stderr.write("refusing to export without --confirm\n")
        return 2
    if args.dry_run:
        destination = str(args.jsonl_out) if args.jsonl_out else endpoint
        sys.stdout.write(f"audit export destination: {destination}\n")
        sys.stdout.write(f"checkpoint: {args.checkpoint}\n")
        return 0

    database = Database(settings.database_url)
    import httpx2

    client = httpx2.AsyncClient()
    try:
        source = SqlAlchemyAuditExportSource(database)
        sink: JsonlAuditExportSink | HttpAuditExportSink
        if args.jsonl_out:
            sink = JsonlAuditExportSink(args.jsonl_out)
        else:
            sink = HttpAuditExportSink(
                url=endpoint,
                signing_key=settings.audit_export_signing_key.get_secret_value(),
                client=client,
                allow_insecure_http=settings.audit_export_allow_insecure_http
                or settings.app_env.value in {"local", "test"},
            )
        run = await export_pending(
            source=source,
            sink=sink,
            checkpoints=JsonCheckpointStore(args.checkpoint),
            batch_size=args.batch_size or settings.audit_export_batch_size,
            max_batches=(
                args.max_batches
                if args.max_batches is not None
                else settings.audit_export_max_batches
            ),
        )
    finally:
        await client.aclose()
        await database.dispose()
    sys.stdout.write(render_run(run) + "\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except AuditExportError as exc:
        sys.stderr.write(f"audit export failed closed: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
