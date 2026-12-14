"""Local encrypted-volume object storage adapter.

This is the reviewed local backend for development and single-tenant
deployments where an encrypted volume is mounted. Production S3 support is
deliberately not implemented yet; ``OBJECT_STORAGE_BACKEND=s3`` fails closed at
startup. Keys are content-addressed and validated before any filesystem access.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import tempfile
from pathlib import Path

from test_resolution.domain.errors import (
    EmptyArtifactError,
    InvalidArtifactReferenceError,
)

_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,510}$")


def _resolve(root: Path, key: str) -> Path:
    if (
        not _KEY.fullmatch(key)
        or key.startswith(("/", "\\"))
        or "\\" in key
        or ".." in key.split("/")
        or key.endswith("/")
    ):
        msg = "storage key must be a safe relative path"
        raise InvalidArtifactReferenceError(msg)
    candidate = (root / key).resolve()
    if not candidate.is_relative_to(root.resolve()):
        msg = "storage key escapes the configured root"
        raise InvalidArtifactReferenceError(msg)
    return candidate


class LocalArtifactStore:
    """Content-addressed files under one configured root."""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            self._root.chmod(0o700)

    @property
    def root(self) -> Path:
        return self._root

    async def put(self, key: str, data: bytes, *, content_type: str) -> None:
        del content_type  # stored metadata lives in PostgreSQL, not a sidecar
        if not data:
            msg = "refusing to store an empty artifact"
            raise EmptyArtifactError(msg)
        path = _resolve(self._root, key)
        await asyncio.to_thread(self._write, path, data)

    async def get(self, key: str) -> bytes | None:
        path = _resolve(self._root, key)
        return await asyncio.to_thread(self._read, path)

    async def delete(self, key: str) -> None:
        path = _resolve(self._root, key)
        await asyncio.to_thread(self._delete, path)

    async def exists(self, key: str) -> bool:
        path = _resolve(self._root, key)
        return await asyncio.to_thread(path.is_file)

    @staticmethod
    def _write(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise

    @staticmethod
    def _read(path: Path) -> bytes | None:
        if not path.is_file():
            return None
        return path.read_bytes()

    @staticmethod
    def _delete(path: Path) -> None:
        path.unlink(missing_ok=True)
