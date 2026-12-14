"""Operator-facing backup, verification and restore planning primitives.

The service never runs these functions at request time. They are pure, fully
testable building blocks used by the backup/verification scripts and by the
disaster-recovery runbooks. Keeping the manifest logic out of the scripts means
the same rules can be exercised in CI without a database, a cloud bucket or a
live environment.

A manifest records exactly what a restore needs: the SHA-256 and size of the
encrypted PostgreSQL dump, every content-addressed object in the artifact store,
and the retention policy in force at backup time. Verification is fail-closed:
a missing object, a size mismatch, a hash mismatch or a tampered database dump
is an error, never a warning.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

BACKUP_SCHEMA_VERSION: Literal["1.0"] = "1.0"

#: Fixed restore order. The database is restored before objects because object
#: metadata rows are the authority for which objects are expected to exist. A
#: restore is never considered complete until verification passes.
RESTORE_SEQUENCE: tuple[str, ...] = (
    "freeze-writers",
    "snapshot-current-state",
    "restore-postgres",
    "restore-object-store",
    "verify-manifest",
    "run-migrations",
    "resume-workers",
    "verify-health",
)


class BackupError(Exception):
    """Base class for backup and restore failures."""


class BackupVerificationError(BackupError):
    """A backup did not match its manifest."""


class BackupObject(BaseModel):
    """One artifact object recorded in a backup manifest."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    key: str = Field(min_length=1, max_length=512)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=1)

    @field_validator("key")
    @classmethod
    def _key_is_safe(cls, value: str) -> str:
        if (
            value.startswith(("/", "\\"))
            or "\\" in value
            or "\x00" in value
            or ".." in value.split("/")
        ):
            msg = "backup object keys must be safe relative paths"
            raise ValueError(msg)
        return value


class BackupManifest(BaseModel):
    """A complete, verifiable description of one backup."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    schema_version: Literal["1.0"] = BACKUP_SCHEMA_VERSION
    created_at: datetime
    database_dump_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    database_dump_bytes: int = Field(ge=1)
    evidence_retention_days: int = Field(ge=1, le=3_650)
    objects: tuple[BackupObject, ...]

    @field_validator("created_at")
    @classmethod
    def _created_at_is_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            msg = "backup timestamps must be timezone-aware"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _object_keys_are_unique(self) -> BackupManifest:
        keys = [item.key for item in self.objects]
        if len(keys) != len(set(keys)):
            msg = "backup object keys must be unique"
            raise ValueError(msg)
        return self

    def canonical_json(self) -> str:
        """Return a deterministic serialization suitable for signing."""

        return json.dumps(
            self.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    def digest(self) -> str:
        """SHA-256 of the canonical manifest, for change detection."""

        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


class BackupVerification(BaseModel):
    """Outcome of verifying a backup against its manifest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    verified_objects: int = Field(ge=0)
    verified_bytes: int = Field(ge=0)
    extra_object_keys: tuple[str, ...] = ()
    manifest_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def file_sha256(path: Path) -> str:
    """Hash a file without loading it into memory."""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _object_files(root: Path) -> dict[str, Path]:
    if not root.exists():
        msg = f"object store root does not exist: {root}"
        raise BackupError(msg)
    files: dict[str, Path] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            msg = "object store must not contain symlinks"
            raise BackupError(msg)
        if not path.is_file():
            continue
        key = path.relative_to(root).as_posix()
        files[key] = path
    return files


def build_manifest(
    *,
    created_at: datetime,
    database_dump_path: Path,
    object_root: Path,
    evidence_retention_days: int,
) -> BackupManifest:
    """Describe a dump and object store without modifying either."""

    dump = database_dump_path.resolve()
    if not dump.is_file() or dump.is_symlink():
        msg = "the database dump must be a regular file"
        raise BackupError(msg)
    files = _object_files(object_root.resolve())
    objects = tuple(
        BackupObject(
            key=key,
            sha256=file_sha256(path),
            size_bytes=path.stat().st_size,
        )
        for key, path in sorted(files.items())
    )
    return BackupManifest(
        created_at=created_at,
        database_dump_sha256=file_sha256(dump),
        database_dump_bytes=dump.stat().st_size,
        evidence_retention_days=evidence_retention_days,
        objects=objects,
    )


def verify_manifest(
    manifest: BackupManifest,
    *,
    database_dump_path: Path,
    object_root: Path,
) -> BackupVerification:
    """Verify a restored dump and object store against a manifest.

    Any missing or altered object, or an altered dump, raises
    :class:`BackupVerificationError`. Extra objects are reported but do not fail
    the restore: they are expected when a snapshot is overlaid on a store that
    received new content after the backup.
    """

    problems: list[str] = []
    dump = database_dump_path.resolve()
    if not dump.is_file() or dump.is_symlink():
        problems.append("database dump is missing")
    else:
        if file_sha256(dump) != manifest.database_dump_sha256:
            problems.append("database dump hash does not match the manifest")
        if dump.stat().st_size != manifest.database_dump_bytes:
            problems.append("database dump size does not match the manifest")

    files = _object_files(object_root.resolve())
    verified_objects = 0
    verified_bytes = 0
    for expected in manifest.objects:
        path = files.get(expected.key)
        if path is None:
            problems.append(f"object is missing: {expected.key}")
            continue
        size = path.stat().st_size
        if size != expected.size_bytes:
            problems.append(f"object size does not match: {expected.key}")
            continue
        if file_sha256(path) != expected.sha256:
            problems.append(f"object hash does not match: {expected.key}")
            continue
        verified_objects += 1
        verified_bytes += size

    expected_keys = {item.key for item in manifest.objects}
    extras = tuple(sorted(set(files) - expected_keys))
    if problems:
        detail = "; ".join(problems[:10])
        if len(problems) > 10:
            detail += f"; and {len(problems) - 10} more"
        raise BackupVerificationError(detail)

    return BackupVerification(
        verified_objects=verified_objects,
        verified_bytes=verified_bytes,
        extra_object_keys=extras,
        manifest_digest=manifest.digest(),
    )


def utc_now() -> datetime:
    """Clock seam for scripts and tests."""

    return datetime.now(UTC)
