#!/usr/bin/env python3
"""Verify a restored database dump and object store against a manifest.

    uv run python scripts/verify_backup.py \
        --manifest var/backups/manifest.json \
        --database-dump var/restore/postgres.dump \
        --object-root var/restore/object-store

Exits non-zero on any missing, altered or truncated object, or on a database
dump whose hash or size changed. Extra objects are listed but do not fail:
new content written after the snapshot is expected and safe.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from test_resolution.operations import BackupError, BackupManifest, verify_manifest


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Verify a backup against its manifest.")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--database-dump", type=Path, required=True)
    parser.add_argument("--object-root", type=Path, required=True)
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    manifest = BackupManifest.model_validate_json(args.manifest.read_text(encoding="utf-8"))
    try:
        result = verify_manifest(
            manifest,
            database_dump_path=args.database_dump,
            object_root=args.object_root,
        )
    except BackupError as exc:
        sys.stdout.write(f"Backup verification FAILED: {exc}\n")
        return 1

    sys.stdout.write(
        "Backup verification PASSED\n"
        f"  objects: {result.verified_objects}\n"
        f"  bytes: {result.verified_bytes}\n"
        f"  manifest digest: {result.manifest_digest}\n"
    )
    if result.extra_object_keys:
        sys.stdout.write(
            f"  extra objects (not part of the snapshot): {len(result.extra_object_keys)}\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
