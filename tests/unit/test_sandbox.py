"""Local disposable sandbox lifecycle and path-safety tests."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from test_resolution.adapters.sandbox.local import LocalSandbox
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.errors import (
    PatchValidationError,
    SandboxCleanupError,
    SandboxError,
)
from test_resolution.domain.unified_diff import parse_unified_diff
from test_resolution.ports.sandbox import SandboxHandle, SandboxSpec

BASE_SHA = "0123456789abcdef0123456789abcdef01234567"


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        app_env=AppEnvironment.TEST,
        repository_workspace_root=str(tmp_path / "repo"),
        sandbox_root=str(tmp_path / "sandboxes"),
    )


def write(path: Path, content: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")


def make_sandbox(tmp_path: Path) -> LocalSandbox:
    write(tmp_path / "repo" / "src" / "cart.py", "value = 1\n")
    write(tmp_path / "repo" / "src" / "old.py", "one\ntwo\n")
    write(tmp_path / "repo" / ".git" / "config", "should not be copied\n")
    return LocalSandbox(settings=make_settings(tmp_path))


async def create_handle(sandbox: LocalSandbox) -> SandboxHandle:
    return await sandbox.create(
        SandboxSpec(execution_id=uuid4(), repository="bank/repo", base_commit_sha=BASE_SHA)
    )


def modify_diff(path: str, removed: str, added: str) -> bytes:
    return (f"--- a/{path}\n+++ b/{path}\n@@ -1,1 +1,1 @@\n-{removed}\n+{added}\n").encode()


async def test_create_copies_tree_without_touching_base_or_git(tmp_path: Path) -> None:
    sandbox = make_sandbox(tmp_path)
    handle = await create_handle(sandbox)

    assert handle.file_count == 2
    assert handle.root.is_dir()
    assert (handle.root / "src" / "cart.py").read_text(encoding="utf-8") == "value = 1\n"
    assert not (handle.root / ".git").exists()
    assert len(handle.base_tree_hash) == 64
    assert handle.reference.startswith("sandbox-")

    parsed = parse_unified_diff(modify_diff("src/cart.py", "value = 1", "value = 2"))
    await sandbox.apply(handle, parsed)

    assert (handle.root / "src" / "cart.py").read_text(encoding="utf-8") == "value = 2\n"
    assert (tmp_path / "repo" / "src" / "cart.py").read_text(encoding="utf-8") == "value = 1\n"


async def test_add_modify_and_delete_are_applied(tmp_path: Path) -> None:
    sandbox = make_sandbox(tmp_path)
    handle = await create_handle(sandbox)

    add = b"--- /dev/null\n+++ b/src/new.py\n@@ -0,0 +1,1 @@\n+new\n"
    delete = b"--- a/src/old.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-one\n-two\n"
    await sandbox.apply(handle, parse_unified_diff(add))
    await sandbox.apply(handle, parse_unified_diff(delete))

    assert (handle.root / "src" / "new.py").read_text(encoding="utf-8") == "new\n"
    assert not (handle.root / "src" / "old.py").exists()


async def test_context_mismatch_is_rejected(tmp_path: Path) -> None:
    sandbox = make_sandbox(tmp_path)
    handle = await create_handle(sandbox)
    parsed = parse_unified_diff(modify_diff("src/cart.py", "value = 99", "value = 2"))

    with pytest.raises(PatchValidationError):
        await sandbox.apply(handle, parsed)

    assert (handle.root / "src" / "cart.py").read_text(encoding="utf-8") == "value = 1\n"


async def test_binary_source_is_rejected(tmp_path: Path) -> None:
    write(tmp_path / "repo" / "src" / "blob.py", b"value\x00binary\n")
    sandbox = LocalSandbox(settings=make_settings(tmp_path))
    handle = await create_handle(sandbox)
    parsed = parse_unified_diff(modify_diff("src/blob.py", "value", "other"))

    with pytest.raises(PatchValidationError, match="binary"):
        await sandbox.apply(handle, parsed)


async def test_handle_outside_owned_root_is_rejected(tmp_path: Path) -> None:
    sandbox = make_sandbox(tmp_path)
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    handle = SandboxHandle(
        reference="sandbox-foreign",
        root=foreign,
        base_tree_hash="0" * 64,
        file_count=0,
        total_bytes=0,
    )

    with pytest.raises(SandboxError):
        await sandbox.cleanup(handle)


async def test_cleanup_is_verified_and_leaves_no_workspace(tmp_path: Path) -> None:
    sandbox = make_sandbox(tmp_path)
    handle = await create_handle(sandbox)

    assert await sandbox.cleanup(handle) is True
    assert not handle.root.exists()
    assert list((tmp_path / "sandboxes").iterdir()) == []


async def test_cleanup_failure_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox = make_sandbox(tmp_path)
    handle = await create_handle(sandbox)

    def fail_rmtree(path: Path) -> None:
        del path

    monkeypatch.setattr("shutil.rmtree", fail_rmtree)
    with pytest.raises(SandboxCleanupError):
        await sandbox.cleanup(handle)

    assert handle.root.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks are unavailable on this platform")
async def test_symlink_components_are_rejected(tmp_path: Path) -> None:
    sandbox = make_sandbox(tmp_path)
    handle = await create_handle(sandbox)
    outside = tmp_path / "outside"
    outside.mkdir()
    write(outside / "secret.py", "secret = 1\n")
    os.symlink(outside / "secret.py", handle.root / "src" / "linked.py")

    parsed = parse_unified_diff(modify_diff("src/linked.py", "secret = 1", "secret = 2"))
    with pytest.raises(PatchValidationError, match="symlink"):
        await sandbox.apply(handle, parsed)


async def test_workspace_larger_than_limits_is_rejected(tmp_path: Path) -> None:
    write(tmp_path / "repo" / "src" / "huge.py", "x" * 200)
    settings = Settings(
        _env_file=None,
        app_env=AppEnvironment.TEST,
        repository_workspace_root=str(tmp_path / "repo"),
        sandbox_root=str(tmp_path / "sandboxes"),
        sandbox_max_file_bytes=100,
    )
    sandbox = LocalSandbox(settings=settings)

    with pytest.raises(SandboxError):
        await sandbox.create(
            SandboxSpec(
                execution_id=uuid4(),
                repository="bank/repo",
                base_commit_sha=BASE_SHA,
            )
        )


async def test_missing_base_workspace_is_rejected(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        app_env=AppEnvironment.TEST,
        repository_workspace_root=str(tmp_path / "missing"),
        sandbox_root=str(tmp_path / "sandboxes"),
    )
    sandbox = LocalSandbox(settings=settings)

    with pytest.raises(SandboxError):
        await sandbox.create(
            SandboxSpec(
                execution_id=uuid4(),
                repository="bank/repo",
                base_commit_sha=BASE_SHA,
            )
        )
