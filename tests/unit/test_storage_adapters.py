"""Unit tests for local object storage and artifact source adapters."""

from __future__ import annotations

from pathlib import Path

import pytest

from test_resolution.adapters.artifacts.local import LocalArtifactSource
from test_resolution.adapters.storage.local import LocalArtifactStore
from test_resolution.domain.errors import (
    ArtifactNotFoundError,
    ArtifactTooLargeError,
    EmptyArtifactError,
    InvalidArtifactReferenceError,
)


async def test_store_round_trip(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path / "objects")
    key = "executions/abc/evidence/console_log/deadbeef"

    await store.put(key, b"hello", content_type="text/plain")

    assert await store.exists(key) is True
    assert await store.get(key) == b"hello"
    assert (tmp_path / "objects" / key).read_bytes() == b"hello"

    await store.delete(key)

    assert await store.exists(key) is False
    assert await store.get(key) is None


async def test_store_rejects_empty_content(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path)

    with pytest.raises(EmptyArtifactError):
        await store.put("key", b"", content_type="text/plain")


@pytest.mark.parametrize(
    "key",
    [
        "../escape",
        "/absolute",
        "C:\\temp\\file",
        "a/../../b",
        "trailing/",
        "",
        "bad key",
    ],
)
async def test_store_rejects_unsafe_keys(tmp_path: Path, key: str) -> None:
    store = LocalArtifactStore(tmp_path)

    with pytest.raises(InvalidArtifactReferenceError):
        await store.put(key, b"data", content_type="text/plain")
    with pytest.raises(InvalidArtifactReferenceError):
        await store.get(key)


async def test_store_creates_nested_directories(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path)
    key = "a/b/c/file"

    await store.put(key, b"data", content_type="text/plain")

    assert (tmp_path / key).is_file()


async def test_artifact_source_reads_files(tmp_path: Path) -> None:
    (tmp_path / "artifact-1").write_bytes(b"console output")
    source = LocalArtifactSource(tmp_path)

    payload = await source.fetch("artifact-1", max_bytes=100)

    assert payload.reference == "artifact-1"
    assert payload.data == b"console output"


async def test_artifact_source_rejects_missing_artifact(tmp_path: Path) -> None:
    source = LocalArtifactSource(tmp_path)

    with pytest.raises(ArtifactNotFoundError):
        await source.fetch("missing", max_bytes=100)


async def test_artifact_source_rejects_directories(tmp_path: Path) -> None:
    (tmp_path / "folder").mkdir()
    source = LocalArtifactSource(tmp_path)

    with pytest.raises(ArtifactNotFoundError):
        await source.fetch("folder", max_bytes=100)


async def test_artifact_source_enforces_size_before_reading(tmp_path: Path) -> None:
    (tmp_path / "large").write_bytes(b"x" * 64)
    source = LocalArtifactSource(tmp_path)

    with pytest.raises(ArtifactTooLargeError):
        await source.fetch("large", max_bytes=8)


@pytest.mark.parametrize(
    "reference",
    ["../escape", "/absolute", "C:\\temp", "folder/file", "bad reference", ".."],
)
async def test_artifact_source_rejects_unsafe_references(
    tmp_path: Path,
    reference: str,
) -> None:
    source = LocalArtifactSource(tmp_path)

    with pytest.raises(InvalidArtifactReferenceError):
        await source.fetch(reference, max_bytes=100)
