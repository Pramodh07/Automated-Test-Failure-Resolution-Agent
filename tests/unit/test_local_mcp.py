"""Unit tests for the approved in-process read-only MCP adapter."""

from __future__ import annotations

import hashlib
import io
import os
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from test_resolution.adapters.mcp.local import LocalMcpClient
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.enums import (
    EvidenceClassification,
    EvidenceKind,
    JobStage,
    RedactionStatus,
)
from test_resolution.domain.errors import ToolPermanentError, ToolTransientError
from test_resolution.domain.events import FailureEvent
from test_resolution.domain.evidence import content_hash, storage_key_for
from test_resolution.domain.tools import (
    LOCAL_SERVER,
    TOOL_LOG_SEARCH,
    TOOL_PLAYWRIGHT_SCREENSHOT,
    TOOL_REPO_COMMIT_INFO,
    TOOL_RUNBOOK_SEARCH,
    TOOL_TRACE_SEARCH,
)
from test_resolution.ports.evidence import EvidenceRecord
from tests.support.fakes import (
    InMemoryArtifactStore,
    InMemoryEvidenceStore,
    InMemoryWorkflowStore,
    valid_event_payload,
)


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        app_env=AppEnvironment.TEST,
        runbook_root=str(tmp_path / "runbooks"),
        repository_workspace_root=str(tmp_path / "repository"),
    )


def _write(root: Path, relative: str, content: str | bytes) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.settings = make_settings(tmp_path)
        self.evidence_store = InMemoryEvidenceStore()
        self.artifact_store = InMemoryArtifactStore()
        self.workflow_store = InMemoryWorkflowStore()
        self.client = LocalMcpClient(
            evidence_store=self.evidence_store,
            artifact_store=self.artifact_store,
            settings=self.settings,
            workflow_store=self.workflow_store,
            clock=lambda: datetime(2026, 1, 1, tzinfo=UTC),
        )
        self.execution_id = uuid4()

    async def seed_execution(self) -> UUID:
        event = FailureEvent.model_validate(valid_event_payload())
        result = await self.workflow_store.create_execution(
            event=event,
            correlation_id="mcp-adapter-test",
            actor_id="test",
            job_stage=JobStage.VALIDATE_EVENT,
            max_attempts=3,
        )
        self.execution_id = result.execution.id
        return self.execution_id

    async def add_evidence(
        self,
        text: str | bytes,
        *,
        kind: EvidenceKind = EvidenceKind.CONSOLE_LOG,
        redaction_status: RedactionStatus = RedactionStatus.REDACTED,
        mime_type: str = "text/plain",
        expires_at: datetime | None = None,
        override_hash: str | None = None,
    ) -> EvidenceRecord:
        data = text.encode("utf-8") if isinstance(text, str) else text
        digest = content_hash(data)
        key = storage_key_for(execution_id=self.execution_id, kind=kind, content_hash=digest)
        await self.artifact_store.put(key, data, content_type=mime_type)
        record = EvidenceRecord(
            id=uuid4(),
            execution_id=self.execution_id,
            kind=kind,
            storage_key=key,
            content_hash=override_hash or digest,
            source="test",
            source_reference="artifact-test",
            mime_type=mime_type,
            size_bytes=len(data),
            redaction_status=redaction_status,
            classification=EvidenceClassification.CONFIDENTIAL,
            created_at=datetime(2025, 12, 31, tzinfo=UTC),
            expires_at=expires_at,
        )
        return await self.evidence_store.add(record)


async def test_log_search_is_literal_case_insensitive_and_line_numbered(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    await harness.add_evidence(
        "first line\nTimeoutError: the Pay button was not visible\nlast line\n"
    )

    result = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_LOG_SEARCH,
        arguments={"query": "timeouterror", "limit": 10},
    )

    assert result.payload["summary"] == "Found 1 matching log line(s)."
    assert result.payload["records"][0]["line"] == 2
    assert "Pay button" in result.payload["records"][0]["snippet"]


async def test_log_search_skips_untrusted_evidence(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    await harness.add_evidence(
        "TimeoutError expired\n",
        expires_at=datetime(2025, 1, 1, tzinfo=UTC),
    )
    await harness.add_evidence(
        "TimeoutError failed redaction\n",
        redaction_status=RedactionStatus.FAILED,
    )
    await harness.add_evidence(
        b"TimeoutError binary \x00 data",
    )
    await harness.add_evidence(
        "TimeoutError tampered\n",
        override_hash="0" * 64,
    )

    result = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_LOG_SEARCH,
        arguments={"query": "TimeoutError"},
    )

    assert result.payload["records"] == []
    assert result.payload["summary"] == "No matching log lines were found."


async def test_log_search_only_reads_log_evidence_kinds(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    await harness.add_evidence(
        "TimeoutError in source\n",
        kind=EvidenceKind.SOURCE_FILE,
    )
    await harness.add_evidence(
        "TimeoutError in console\n",
        kind=EvidenceKind.CONSOLE_LOG,
    )

    result = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_LOG_SEARCH,
        arguments={"query": "TimeoutError"},
    )

    assert len(result.payload["records"]) == 1
    assert "console" in result.payload["records"][0]["snippet"]


async def test_log_search_bounds_snippet_and_marks_truncation(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    await harness.add_evidence("TimeoutError " + "x" * 5_000 + "\n")

    result = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_LOG_SEARCH,
        arguments={"query": "TimeoutError"},
    )

    assert result.payload["truncated"] is True
    assert len(result.payload["records"][0]["snippet"]) == 4_000


async def test_trace_search_reads_bounded_text_entries_inside_trace_archives(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)
    archive = _zip_bytes(
        {
            "0-trace.trace": b'{"type":"before"}\nTimeoutError: the Pay button was not visible\n',
            "0-trace.network": b'{"status":500,"url":"/pay"}\n',
            "resources/icon.png": b"\x89PNG\r\n",
            "nested/binary.log": b"TimeoutError\x00binary",
        }
    )
    await harness.add_evidence(archive, kind=EvidenceKind.TRACE, mime_type="application/zip")

    result = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_TRACE_SEARCH,
        arguments={"query": "timeouterror", "limit": 10},
    )

    assert result.payload["summary"] == "Found 1 matching trace line(s)."
    record = result.payload["records"][0]
    assert record["source"].endswith("0-trace.trace")
    assert record["line"] == 2
    assert "Pay button" in record["snippet"]


async def test_trace_search_skips_expired_malformed_and_tampered_archives(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)
    await harness.add_evidence(
        _zip_bytes({"trace.trace": b"TimeoutError expired\n"}),
        kind=EvidenceKind.TRACE,
        mime_type="application/zip",
        expires_at=datetime(2025, 1, 1, tzinfo=UTC),
    )
    await harness.add_evidence(
        b"not a zip archive TimeoutError",
        kind=EvidenceKind.TRACE,
        mime_type="application/zip",
    )
    await harness.add_evidence(
        _zip_bytes({"trace.trace": b"TimeoutError tampered\n"}),
        kind=EvidenceKind.TRACE,
        mime_type="application/zip",
        override_hash="0" * 64,
    )

    result = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_TRACE_SEARCH,
        arguments={"query": "TimeoutError"},
    )

    assert result.payload["records"] == []
    assert result.payload["summary"] == "No matching trace lines were found."


async def test_trace_search_bounds_snippets_and_result_count(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    long_line = "TimeoutError " + "x" * 5_000 + "\n"
    archive = _zip_bytes(
        {
            "first.trace": long_line.encode("utf-8"),
            "second.network": b"TimeoutError two\n",
        }
    )
    await harness.add_evidence(archive, kind=EvidenceKind.TRACE, mime_type="application/zip")

    bounded = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_TRACE_SEARCH,
        arguments={"query": "TimeoutError", "limit": 1},
    )
    assert bounded.payload["truncated"] is True
    assert len(bounded.payload["records"]) == 1
    assert len(bounded.payload["records"][0]["snippet"]) == 4_000

    all_matches = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_TRACE_SEARCH,
        arguments={"query": "TimeoutError", "limit": 10},
    )
    assert len(all_matches.payload["records"]) == 2
    assert all_matches.payload["truncated"] is True


async def test_playwright_snapshot_reads_bounded_text_evidence(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    first = await harness.add_evidence("snapshot one")
    await harness.add_evidence("snapshot two")

    result = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool="playwright_snapshot",
        arguments={"evidence_id": str(first.id)},
    )

    assert result.payload["records"] == [
        {"source": f"evidence:{first.id}", "line": None, "snippet": "snapshot one"}
    ]

    everything = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool="playwright_snapshot",
        arguments={},
    )
    assert len(everything.payload["records"]) == 2


async def test_playwright_screenshot_returns_metadata_never_image_bytes(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    screenshot = await harness.add_evidence(
        b"\x89PNG\r\n\x1a\nsensitive-pixels",
        kind=EvidenceKind.SCREENSHOT,
        mime_type="image/png",
    )
    await harness.add_evidence(
        b"\x89PNG expired",
        kind=EvidenceKind.SCREENSHOT,
        mime_type="image/png",
        expires_at=datetime(2025, 1, 1, tzinfo=UTC),
    )
    await harness.add_evidence(
        b"\x89PNG failed",
        kind=EvidenceKind.SCREENSHOT,
        mime_type="image/png",
        redaction_status=RedactionStatus.FAILED,
    )
    await harness.add_evidence("not a screenshot", kind=EvidenceKind.CONSOLE_LOG)

    result = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_PLAYWRIGHT_SCREENSHOT,
        arguments={},
    )

    assert len(result.payload["records"]) == 1
    record = result.payload["records"][0]
    assert record["source"] == f"evidence:{screenshot.id}"
    assert "image/png" in record["snippet"]
    assert screenshot.content_hash in record["snippet"]
    assert "sensitive-pixels" not in str(result.payload)


async def test_playwright_screenshot_filters_by_evidence_and_handles_absence(
    tmp_path: Path,
) -> None:
    harness = Harness(tmp_path)
    first = await harness.add_evidence(
        b"\x89PNG one", kind=EvidenceKind.SCREENSHOT, mime_type="image/png"
    )
    await harness.add_evidence(b"\x89PNG two", kind=EvidenceKind.SCREENSHOT, mime_type="image/png")

    filtered = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_PLAYWRIGHT_SCREENSHOT,
        arguments={"evidence_id": str(first.id)},
    )
    assert [record["source"] for record in filtered.payload["records"]] == [f"evidence:{first.id}"]

    empty = await harness.client.call_tool(
        execution_id=uuid4(),
        server=LOCAL_SERVER,
        tool=TOOL_PLAYWRIGHT_SCREENSHOT,
        arguments={},
    )
    assert empty.payload["records"] == []
    assert "No screenshot evidence" in empty.payload["summary"]


async def test_repo_commit_info_reads_event_and_diff_metadata(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    await harness.seed_execution()
    diff = await harness.add_evidence(
        "diff --git a/tests/checkout.spec.ts b/tests/checkout.spec.ts\n",
        kind=EvidenceKind.COMMIT_DIFF,
    )

    result = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_REPO_COMMIT_INFO,
        arguments={},
    )

    sources = [record["source"] for record in result.payload["records"]]
    assert sources[0].startswith("commit:")
    assert sources[1] == f"evidence:{diff.id}"
    snippet = result.payload["records"][0]["snippet"]
    assert "repository=bank/example-checkout" in snippet
    assert "branch=feature/checkout-fix" in snippet
    assert "diff --git" not in str(result.payload)


async def test_repo_commit_info_requires_execution_metadata(tmp_path: Path) -> None:
    harness = Harness(tmp_path)

    with pytest.raises(ToolPermanentError):
        await harness.client.call_tool(
            execution_id=harness.execution_id,
            server=LOCAL_SERVER,
            tool=TOOL_REPO_COMMIT_INFO,
            arguments={},
        )


async def test_runbook_search_reads_only_approved_text_files(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    root = Path(harness.settings.runbook_root)
    _write(root, "checkout.md", "# Runbook\nFlaky checkout timeout\n")
    _write(root, "notes.txt", "timeout retry guidance\n")
    _write(root, "image.png", b"\x89PNG\r\n")
    _write(root, "nested/retry.rst", "timeout in nested runbook\n")

    result = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_RUNBOOK_SEARCH,
        arguments={"query": "timeout", "limit": 10},
    )

    sources = {record["source"] for record in result.payload["records"]}
    assert sources == {"checkout.md", "notes.txt", "nested/retry.rst"}


async def test_runbook_search_missing_root_returns_no_results(tmp_path: Path) -> None:
    harness = Harness(tmp_path)

    result = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool=TOOL_RUNBOOK_SEARCH,
        arguments={"query": "timeout"},
    )

    assert result.payload["records"] == []
    assert "No matching runbook lines" in result.payload["summary"]


async def test_repo_read_file_returns_bounded_utf8_text(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    root = Path(harness.settings.repository_workspace_root)
    _write(root, "src/app.py", "print('hello')\n")

    result = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool="repo_read_file",
        arguments={"path": "src/app.py", "max_bytes": 1_000},
    )

    assert result.payload["records"][0]["source"] == "src/app.py"
    assert result.payload["records"][0]["snippet"].splitlines() == ["print('hello')"]
    assert result.payload["truncated"] is False


async def test_repo_read_file_truncates_at_the_requested_limit(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    root = Path(harness.settings.repository_workspace_root)
    _write(root, "big.txt", "x" * 100)

    result = await harness.client.call_tool(
        execution_id=harness.execution_id,
        server=LOCAL_SERVER,
        tool="repo_read_file",
        arguments={"path": "big.txt", "max_bytes": 10},
    )

    assert result.payload["truncated"] is True
    assert len(result.payload["records"][0]["snippet"]) == 10


@pytest.mark.parametrize(
    "path",
    ["../secret.txt", "/etc/passwd", "src\\app.py", "src/../../secret.txt", "bad\x00path"],
)
async def test_repo_read_file_rejects_unsafe_paths(tmp_path: Path, path: str) -> None:
    harness = Harness(tmp_path)

    with pytest.raises(ToolPermanentError):
        await harness.client.call_tool(
            execution_id=harness.execution_id,
            server=LOCAL_SERVER,
            tool="repo_read_file",
            arguments={"path": path, "max_bytes": 100},
        )


async def test_repo_read_file_rejects_missing_binary_and_directories(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    root = Path(harness.settings.repository_workspace_root)
    _write(root, "binary.dat", b"abc\x00def")
    _write(root, "folder/.keep", "")

    for path in ("missing.txt", "binary.dat", "folder"):
        with pytest.raises(ToolPermanentError):
            await harness.client.call_tool(
                execution_id=harness.execution_id,
                server=LOCAL_SERVER,
                tool="repo_read_file",
                arguments={"path": path, "max_bytes": 100},
            )


async def test_repo_read_file_rejects_symlinks(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    root = Path(harness.settings.repository_workspace_root)
    target = _write(root, "target.txt", "secret")
    link = root / "link.txt"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable on this platform")

    with pytest.raises(ToolPermanentError):
        await harness.client.call_tool(
            execution_id=harness.execution_id,
            server=LOCAL_SERVER,
            tool="repo_read_file",
            arguments={"path": "link.txt", "max_bytes": 100},
        )


async def test_unapproved_server_and_tool_are_rejected(tmp_path: Path) -> None:
    harness = Harness(tmp_path)

    with pytest.raises(ToolPermanentError):
        await harness.client.call_tool(
            execution_id=harness.execution_id,
            server="remote",
            tool=TOOL_LOG_SEARCH,
            arguments={"query": "timeout"},
        )
    with pytest.raises(ToolPermanentError):
        await harness.client.call_tool(
            execution_id=harness.execution_id,
            server=LOCAL_SERVER,
            tool="shell_exec",
            arguments={},
        )


class FailingArtifactStore(InMemoryArtifactStore):
    async def get(self, key: str) -> bytes | None:
        del key
        msg = "volume unavailable"
        raise OSError(msg)


class BrokenHandlerClient(LocalMcpClient):
    async def _log_search(
        self,
        execution_id: UUID,
        arguments: Any,
    ) -> Any:
        del execution_id, arguments
        msg = "adapter bug"
        raise ValueError(msg)


async def test_storage_outage_is_transient_and_adapter_bugs_fail_closed(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    evidence_store = InMemoryEvidenceStore()
    artifact_store = FailingArtifactStore()
    client = LocalMcpClient(
        evidence_store=evidence_store,
        artifact_store=artifact_store,
        settings=settings,
    )
    execution_id = uuid4()
    record = EvidenceRecord(
        id=uuid4(),
        execution_id=execution_id,
        kind=EvidenceKind.CONSOLE_LOG,
        storage_key="object",
        content_hash=hashlib.sha256(b"x").hexdigest(),
        source="test",
        source_reference="artifact-test",
        mime_type="text/plain",
        size_bytes=1,
        redaction_status=RedactionStatus.REDACTED,
        classification=EvidenceClassification.CONFIDENTIAL,
        created_at=datetime.now(UTC) - timedelta(minutes=1),
        expires_at=None,
    )
    await evidence_store.add(record)

    with pytest.raises(ToolTransientError):
        await client.call_tool(
            execution_id=execution_id,
            server=LOCAL_SERVER,
            tool=TOOL_LOG_SEARCH,
            arguments={"query": "timeout"},
        )

    broken = BrokenHandlerClient(
        evidence_store=evidence_store,
        artifact_store=artifact_store,
        settings=settings,
    )
    with pytest.raises(ToolPermanentError):
        await broken.call_tool(
            execution_id=execution_id,
            server=LOCAL_SERVER,
            tool=TOOL_LOG_SEARCH,
            arguments={"query": "timeout"},
        )


async def test_close_is_a_no_op(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    await harness.client.aclose()
