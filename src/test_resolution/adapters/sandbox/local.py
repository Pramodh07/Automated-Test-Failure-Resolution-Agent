"""Local disposable workspace adapter.

The base workspace is copied into a process-owned sandbox root. Nothing is
executed: diffs are applied by the pure domain applier after checking every path
and context line. The source tree is never written to, and cleanup is only
reported successful after the directory is gone.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from test_resolution.config.settings import Settings
from test_resolution.domain.errors import (
    PatchValidationError,
    SandboxCleanupError,
    SandboxError,
    SandboxUnavailableError,
)
from test_resolution.domain.hashing import hash_payload
from test_resolution.domain.patches import ChangeKind, ParsedDiff, normalize_repository_path
from test_resolution.domain.unified_diff import apply_file_diff
from test_resolution.observability import get_metrics, span
from test_resolution.ports.sandbox import AppliedPatch, SandboxHandle, SandboxSpec

_SKIPPED_DIRECTORIES = frozenset({".git", ".hg", ".svn", "__pycache__", "node_modules"})
_MANIFEST_VERSION = 1


@dataclass(frozen=True, slots=True)
class _BaseManifest:
    tree_hash: str
    file_count: int
    total_bytes: int


class LocalSandbox:
    """Copy-on-create, destroy-after-use workspace under a configured root."""

    def __init__(self, *, settings: Settings) -> None:
        self._source_root = Path(settings.repository_workspace_root)
        self._sandbox_root = Path(settings.sandbox_root)
        self._max_files = settings.sandbox_max_files
        self._max_total_bytes = settings.sandbox_max_total_bytes
        self._max_file_bytes = settings.sandbox_max_file_bytes
        self._prefix = "sandbox-"

    async def create(self, spec: SandboxSpec) -> SandboxHandle:
        try:
            async with span(
                "sandbox.create",
                attributes={
                    "sandbox.base_commit": spec.base_commit_sha,
                    "sandbox.repository": spec.repository,
                },
            ):
                handle = await asyncio.to_thread(self._create_sync, spec)
        except Exception:
            get_metrics().record_sandbox_operation(operation="create", status="failed")
            raise
        get_metrics().record_sandbox_operation(operation="create", status="succeeded")
        return handle

    async def apply(self, handle: SandboxHandle, parsed: ParsedDiff) -> AppliedPatch:
        try:
            async with span(
                "sandbox.apply",
                attributes={"sandbox.files": len(parsed.paths)},
            ):
                applied = await asyncio.to_thread(self._apply_sync, handle, parsed)
        except Exception:
            get_metrics().record_sandbox_operation(operation="apply", status="failed")
            raise
        get_metrics().record_sandbox_operation(operation="apply", status="succeeded")
        return applied

    async def cleanup(self, handle: SandboxHandle) -> bool:
        try:
            async with span("sandbox.cleanup"):
                verified = await asyncio.to_thread(self._cleanup_sync, handle)
        except Exception:
            get_metrics().record_sandbox_operation(operation="cleanup", status="failed")
            raise
        get_metrics().record_sandbox_operation(
            operation="cleanup",
            status="succeeded" if verified else "failed",
        )
        return verified

    async def exists(self, handle: SandboxHandle) -> bool:
        return handle.root.is_dir()

    def _create_sync(self, spec: SandboxSpec) -> SandboxHandle:
        try:
            source_root = self._source_root.resolve(strict=True)
        except OSError as exc:
            raise SandboxUnavailableError("approved repository workspace is unavailable") from exc
        if not source_root.is_dir():
            raise SandboxUnavailableError("approved repository workspace is not a directory")
        try:
            sandbox_root = self._sandbox_root.resolve()
        except OSError as exc:
            raise SandboxUnavailableError("sandbox root could not be resolved") from exc
        if source_root == sandbox_root or sandbox_root.is_relative_to(source_root):
            raise SandboxError("sandbox root must not live inside the immutable base workspace")
        if source_root.is_relative_to(sandbox_root):
            raise SandboxError("immutable base workspace must not live inside the sandbox root")

        sandbox_root.mkdir(parents=True, exist_ok=True)
        reference = f"{self._prefix}{spec.execution_id}-{uuid.uuid4().hex}"
        target = sandbox_root / reference
        target.mkdir(mode=0o700)
        try:
            manifest = self._copy_tree(source_root, target)
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise
        return SandboxHandle(
            reference=reference,
            root=target,
            base_tree_hash=manifest.tree_hash,
            file_count=manifest.file_count,
            total_bytes=manifest.total_bytes,
        )

    def _copy_tree(self, source_root: Path, target_root: Path) -> _BaseManifest:
        manifest: list[dict[str, object]] = []
        total_bytes = 0
        for current_root, directory_names, file_names in os.walk(
            source_root,
            topdown=True,
            followlinks=False,
        ):
            current = Path(current_root)
            directory_names[:] = sorted(
                name
                for name in directory_names
                if name not in _SKIPPED_DIRECTORIES and not (current / name).is_symlink()
            )
            for file_name in sorted(file_names):
                source = current / file_name
                if source.is_symlink() or not source.is_file():
                    continue
                relative = source.relative_to(source_root).as_posix()
                size = source.stat().st_size
                if size > self._max_file_bytes:
                    raise SandboxError(f"base file exceeds the sandbox size limit: {relative}")
                total_bytes += size
                if total_bytes > self._max_total_bytes:
                    raise SandboxError("base workspace exceeds the sandbox byte limit")
                if len(manifest) + 1 > self._max_files:
                    raise SandboxError("base workspace exceeds the sandbox file limit")
                destination = target_root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                with source.open("rb") as reader, destination.open("wb") as writer:
                    while chunk := reader.read(1_048_576):
                        digest.update(chunk)
                        writer.write(chunk)
                manifest.append(
                    {
                        "path": relative,
                        "sha256": digest.hexdigest(),
                        "size": size,
                    }
                )
        return _BaseManifest(
            tree_hash=hash_payload({"version": _MANIFEST_VERSION, "files": manifest}),
            file_count=len(manifest),
            total_bytes=total_bytes,
        )

    def _apply_sync(self, handle: SandboxHandle, parsed: ParsedDiff) -> AppliedPatch:
        root = self._validated_root(handle)
        for file_diff in parsed.files:
            target = self._safe_target(root, file_diff.path)
            if file_diff.change_kind is ChangeKind.ADD:
                if target.exists() or target.is_symlink():
                    raise PatchValidationError("added file already exists in the sandbox")
                old_text = None
            else:
                if not target.exists() or target.is_symlink() or not target.is_file():
                    raise PatchValidationError("changed file is missing or not a regular file")
                raw = target.read_bytes()
                if len(raw) > self._max_file_bytes:
                    raise PatchValidationError("source file exceeds the sandbox size limit")
                try:
                    old_text = raw.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise PatchValidationError("binary files are not patchable") from exc
                if "\x00" in old_text:
                    raise PatchValidationError("binary files are not patchable")

            new_text = apply_file_diff(old_text, file_diff)
            encoded = new_text.encode("utf-8")
            if len(encoded) > self._max_file_bytes:
                raise PatchValidationError("patched file exceeds the sandbox size limit")

            if file_diff.change_kind is ChangeKind.DELETE:
                target.unlink()
                continue

            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.parent.is_symlink() or not self._resolved_within(root, target.parent):
                    raise PatchValidationError("patched path escapes the sandbox")
                temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
                try:
                    temporary.write_bytes(encoded)
                    os.replace(temporary, target)
                finally:
                    if temporary.exists():
                        temporary.unlink(missing_ok=True)
            except OSError as exc:
                raise SandboxError("patch could not be written to the sandbox") from exc

        return AppliedPatch(files=parsed.files, base_tree_hash=handle.base_tree_hash)

    def _cleanup_sync(self, handle: SandboxHandle) -> bool:
        root = self._validated_root(handle, must_exist=False)
        try:
            shutil.rmtree(root)
        except FileNotFoundError:
            return True
        except OSError as exc:
            raise SandboxCleanupError("sandbox could not be removed") from exc
        if root.exists() or root.is_symlink():
            raise SandboxCleanupError("sandbox still exists after cleanup")
        return True

    def _validated_root(self, handle: SandboxHandle, *, must_exist: bool = True) -> Path:
        try:
            sandbox_root = self._sandbox_root.resolve()
            root = handle.root.resolve(strict=False)
        except OSError as exc:
            raise SandboxError("sandbox path could not be resolved") from exc
        if root.parent != sandbox_root or not root.name.startswith(self._prefix):
            raise SandboxError("sandbox handle does not point at an owned workspace")
        if root.is_symlink():
            raise SandboxError("sandbox root must not be a symlink")
        if must_exist and not root.is_dir():
            raise SandboxError("sandbox workspace is missing")
        return root

    def _safe_target(self, root: Path, raw_path: str) -> Path:
        try:
            path = normalize_repository_path(raw_path)
        except ValueError as exc:
            raise PatchValidationError("patch path is not safe") from exc
        candidate = root / path
        current = root
        for part in path.split("/"):
            current = current / part
            if current.is_symlink():
                raise PatchValidationError("symlinks are not allowed in the sandbox")
        if not self._resolved_within(root, candidate):
            raise PatchValidationError("patch path escapes the sandbox")
        return candidate

    @staticmethod
    def _resolved_within(root: Path, candidate: Path) -> bool:
        try:
            return candidate.resolve(strict=False).is_relative_to(root.resolve())
        except OSError:
            return False
