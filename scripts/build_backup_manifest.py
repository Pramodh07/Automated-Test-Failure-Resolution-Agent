#!/usr/bin/env python3
"""Build a reviewed backup manifest for a PostgreSQL dump and object store.

Run from a trusted operator environment after the database dump and object-store
snapshot have completed:

    uv run python scripts/build_backup_manifest.py \
        --database-dump var/backups/postgres.dump \
        --object-root var/object-store \
        --out var/backups/manifest.json

The manifest is content-addressed and deterministic; storing it beside the
backup lets a restore prove that nothing changed in transit.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from test_resolution.config.settings import get_settings
from test_resolution.operations import build_manifest


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build a backup manifest.")
    parser.add_argument("--database-dump", type=Path, required=True)
    parser.add_argument("--object-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--retention-days",
        type=int,
        default=None,
        help="defaults to EVIDENCE_RETENTION_DAYS",
    )
    parser.add_argument(
        "--created-at",
        default=None,
        help="ISO-8601 timestamp; defaults to the current UTC time",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    retention_days = args.retention_days
    if retention_days is None:
        retention_days = get_settings().evidence_retention_days
    created_at = (
        datetime.fromisoformat(args.created_at)
        if args.created_at is not None
        else datetime.now(UTC)
    )
    manifest = build_manifest(
        created_at=created_at,
        database_dump_path=args.database_dump,
        object_root=args.object_root,
        evidence_retention_days=retention_days,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(manifest.model_dump_json(indent=2) + "\n", encoding="utf-8")
    sys.stdout.write(
        f"Manifest written to {args.out}\n"
        f"  objects: {len(manifest.objects)}\n"
        f"  digest: {manifest.digest()}\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
