"""Local CI artifact source adapter.

CI publishes artifacts under an authenticated drop directory using opaque
references. The adapter never accepts URLs or paths and enforces the per-artifact
size limit before reading, so a malicious reference cannot exhaust memory or
escape the configured root.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from test_resolution.domain.errors import (
    ArtifactNotFoundError,
    ArtifactSourceUnavailableError,
    ArtifactTooLargeError,
    InvalidArtifactReferenceError,
)
from test_resolution.ports.artifacts import ArtifactPayload

_REFERENCE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")


def _resolve(root: Path, reference: str) -> Path:
    if (
        not _REFERENCE.fullmatch(reference)
        or reference.startswith(("/", "\\"))
        or ".." in reference.split("/")
        or "\\" in reference
    ):
        msg = "artifact reference must be a simple opaque identifier"
        raise InvalidArtifactReferenceError(msg)
    candidate = (root / reference).resolve()
    if not candidate.is_relative_to(root.resolve()):
        msg = "artifact reference escapes the configured root"
        raise InvalidArtifactReferenceError(msg)
    return candidate


class LocalArtifactSource:
    """Read artifacts from a local CI drop directory."""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)

    @property
    def root(self) -> Path:
        return self._root

    async def fetch(self, reference: str, *, max_bytes: int) -> ArtifactPayload:
        path = _resolve(self._root, reference)
        return await asyncio.to_thread(self._fetch, reference, path, max_bytes)

    @staticmethod
    def _fetch(reference: str, path: Path, max_bytes: int) -> ArtifactPayload:
        if path.is_symlink() or not path.is_file():
            msg = f"artifact {reference} is not available"
            raise ArtifactNotFoundError(msg)
        try:
            size = path.stat().st_size
            if size > max_bytes:
                msg = f"artifact {reference} exceeds the {max_bytes}-byte limit"
                raise ArtifactTooLargeError(msg)
            data = path.read_bytes()
        except OSError as exc:
            msg = f"artifact {reference} could not be read"
            raise ArtifactSourceUnavailableError(msg) from exc
        return ArtifactPayload(reference=reference, data=data, content_type=None)
