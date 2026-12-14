"""Object storage and CI artifact source ports.

Large evidence never enters PostgreSQL. The workflow stores content-addressed
objects through :class:`ArtifactStore` and resolves opaque CI references through
an authenticated :class:`ArtifactSource`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class ArtifactPayload:
    """Bytes returned for one opaque artifact reference."""

    reference: str
    data: bytes
    content_type: str | None = None


class ArtifactStore(Protocol):
    """Encrypted object storage for redacted evidence."""

    async def put(self, key: str, data: bytes, *, content_type: str) -> None: ...

    async def get(self, key: str) -> bytes | None: ...

    async def delete(self, key: str) -> None: ...

    async def exists(self, key: str) -> bool: ...


class ArtifactSource(Protocol):
    """Authenticated source of CI artifacts referenced by an event."""

    async def fetch(self, reference: str, *, max_bytes: int) -> ArtifactPayload: ...
