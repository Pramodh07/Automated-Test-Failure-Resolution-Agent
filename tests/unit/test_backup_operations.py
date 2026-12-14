"""Backup manifest and restore-verification tests.

These tests exercise the same functions used by the operator scripts: no
database, cloud bucket or live environment is required.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from test_resolution.operations import (
    RESTORE_SEQUENCE,
    BackupError,
    BackupManifest,
    BackupObject,
    BackupVerificationError,
    build_manifest,
    verify_manifest,
)

_CREATED_AT = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _backup(tmp_path: Path) -> tuple[bytes, Path, Path]:
    dump = _write(tmp_path / "backup" / "postgres.dump", b"encrypted-dump-bytes")
    objects = tmp_path / "backup" / "objects"
    _write(objects / "executions" / "a" / "evidence" / "x", b"first-object")
    _write(objects / "executions" / "b" / "evidence" / "y", b"second-object")
    manifest = build_manifest(
        created_at=_CREATED_AT,
        database_dump_path=dump,
        object_root=objects,
        evidence_retention_days=30,
    )
    return manifest.model_dump_json().encode(), dump, objects


def _load(payload: bytes) -> BackupManifest:
    return BackupManifest.model_validate_json(payload)


def test_build_manifest_records_every_object_deterministically(tmp_path: Path) -> None:
    payload, dump, objects = _backup(tmp_path)
    manifest = _load(payload)

    assert manifest.schema_version == "1.0"
    assert manifest.database_dump_bytes == dump.stat().st_size
    assert [item.key for item in manifest.objects] == [
        "executions/a/evidence/x",
        "executions/b/evidence/y",
    ]
    assert manifest.evidence_retention_days == 30
    # Rebuilding from the same inputs yields the same digest.
    rebuilt = build_manifest(
        created_at=_CREATED_AT,
        database_dump_path=dump,
        object_root=objects,
        evidence_retention_days=30,
    )
    assert rebuilt.digest() == manifest.digest()


def test_verification_accepts_an_untouched_backup(tmp_path: Path) -> None:
    payload, dump, objects = _backup(tmp_path)
    manifest = _load(payload)

    result = verify_manifest(manifest, database_dump_path=dump, object_root=objects)

    assert result.verified_objects == 2
    assert result.verified_bytes == len(b"first-object") + len(b"second-object")
    assert result.extra_object_keys == ()
    assert result.manifest_digest == manifest.digest()


def test_verification_rejects_a_tampered_database_dump(tmp_path: Path) -> None:
    payload, dump, objects = _backup(tmp_path)
    manifest = _load(payload)
    dump.write_bytes(b"tampered-dump-bytes!")

    with pytest.raises(BackupVerificationError, match="database dump hash"):
        verify_manifest(manifest, database_dump_path=dump, object_root=objects)


def test_verification_rejects_a_missing_database_dump(tmp_path: Path) -> None:
    payload, dump, objects = _backup(tmp_path)
    manifest = _load(payload)
    dump.unlink()

    with pytest.raises(BackupVerificationError, match="database dump is missing"):
        verify_manifest(manifest, database_dump_path=dump, object_root=objects)


def test_verification_rejects_a_deleted_object(tmp_path: Path) -> None:
    payload, dump, objects = _backup(tmp_path)
    manifest = _load(payload)
    (objects / "executions" / "a" / "evidence" / "x").unlink()

    with pytest.raises(BackupVerificationError, match="object is missing"):
        verify_manifest(manifest, database_dump_path=dump, object_root=objects)


def test_verification_rejects_an_altered_object(tmp_path: Path) -> None:
    payload, dump, objects = _backup(tmp_path)
    manifest = _load(payload)
    _write(objects / "executions" / "b" / "evidence" / "y", b"second-0bject")

    with pytest.raises(BackupVerificationError, match="object hash does not match"):
        verify_manifest(manifest, database_dump_path=dump, object_root=objects)


def test_verification_rejects_a_truncated_object(tmp_path: Path) -> None:
    payload, dump, objects = _backup(tmp_path)
    manifest = _load(payload)
    _write(objects / "executions" / "a" / "evidence" / "x", b"first")

    with pytest.raises(BackupVerificationError, match="object size does not match"):
        verify_manifest(manifest, database_dump_path=dump, object_root=objects)


def test_verification_reports_but_tolerates_extra_objects(tmp_path: Path) -> None:
    payload, dump, objects = _backup(tmp_path)
    manifest = _load(payload)
    _write(objects / "executions" / "c" / "evidence" / "z", b"new-content")

    result = verify_manifest(manifest, database_dump_path=dump, object_root=objects)

    assert result.verified_objects == 2
    assert result.extra_object_keys == ("executions/c/evidence/z",)


def test_manifest_rejects_unsafe_object_keys() -> None:
    for key in ("../escaped", "/absolute", "a\\b", "a/../b"):
        with pytest.raises(ValidationError, match="safe relative paths"):
            BackupObject(key=key, sha256="0" * 64, size_bytes=1)


def test_manifest_rejects_duplicate_object_keys() -> None:
    item = BackupObject(key="executions/a", sha256="0" * 64, size_bytes=1)

    with pytest.raises(ValidationError, match="keys must be unique"):
        BackupManifest(
            created_at=_CREATED_AT,
            database_dump_sha256="0" * 64,
            database_dump_bytes=1,
            evidence_retention_days=30,
            objects=(item, item),
        )


def test_manifest_requires_a_timezone_aware_timestamp() -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        BackupManifest(
            created_at=datetime(2026, 12, 10, 9, 0),
            database_dump_sha256="0" * 64,
            database_dump_bytes=1,
            evidence_retention_days=30,
            objects=(),
        )


def test_build_manifest_rejects_a_missing_object_root(tmp_path: Path) -> None:
    dump = _write(tmp_path / "postgres.dump", b"dump")

    with pytest.raises(BackupError, match="object store root does not exist"):
        build_manifest(
            created_at=_CREATED_AT,
            database_dump_path=dump,
            object_root=tmp_path / "missing",
            evidence_retention_days=30,
        )


def test_verification_rejects_a_missing_object_root(tmp_path: Path) -> None:
    payload, dump, _objects = _backup(tmp_path)
    manifest = _load(payload)

    with pytest.raises(BackupError, match="object store root does not exist"):
        verify_manifest(
            manifest,
            database_dump_path=dump,
            object_root=tmp_path / "missing",
        )


def test_restore_sequence_restores_database_before_objects_and_verifies_last() -> None:
    sequence = list(RESTORE_SEQUENCE)

    assert sequence.index("restore-postgres") < sequence.index("restore-object-store")
    assert sequence.index("restore-object-store") < sequence.index("verify-manifest")
    assert sequence.index("verify-manifest") < sequence.index("resume-workers")
    assert sequence[-1] == "verify-health"
    assert len(sequence) == len(set(sequence))
