"""Disposable workspace port.

A sandbox is always a copy of an immutable, pinned base tree. The patch service
never writes to the source workspace and never invokes a shell. Implementations
must verify that cleanup actually removed the workspace.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID

from test_resolution.domain.patches import FileDiff, ParsedDiff


@dataclass(frozen=True, slots=True)
class SandboxSpec:
    execution_id: UUID
    repository: str
    base_commit_sha: str


@dataclass(frozen=True, slots=True)
class SandboxHandle:
    reference: str
    root: Path
    base_tree_hash: str
    file_count: int
    total_bytes: int


@dataclass(frozen=True, slots=True)
class AppliedPatch:
    files: tuple[FileDiff, ...]
    base_tree_hash: str


class Sandbox(Protocol):
    """Ephemeral, disposable copy of the pinned base workspace."""

    async def create(self, spec: SandboxSpec) -> SandboxHandle: ...

    async def apply(self, handle: SandboxHandle, parsed: ParsedDiff) -> AppliedPatch: ...

    async def cleanup(self, handle: SandboxHandle) -> bool: ...

    async def exists(self, handle: SandboxHandle) -> bool: ...
