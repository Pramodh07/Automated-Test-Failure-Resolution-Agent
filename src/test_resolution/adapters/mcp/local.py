"""Approved in-process MCP adapter.

This phase ships a single, deterministic MCP transport that runs in the worker
process. It never spawns a shell, opens a network socket or touches a user
browser. Network MCP transports fail closed at startup until they complete
security review.

Tool output is untrusted. The adapter bounds what it reads; the invocation
service redacts and truncates again before persistence.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from test_resolution.config.settings import Settings
from test_resolution.domain.enums import EvidenceKind, RedactionStatus
from test_resolution.domain.errors import ToolPermanentError, ToolTransientError
from test_resolution.domain.evidence import is_text_kind
from test_resolution.domain.tools import (
    LOCAL_SERVER,
    TOOL_LOG_SEARCH,
    TOOL_PLAYWRIGHT_SCREENSHOT,
    TOOL_PLAYWRIGHT_SNAPSHOT,
    TOOL_REPO_COMMIT_INFO,
    TOOL_REPO_READ_FILE,
    TOOL_RUNBOOK_SEARCH,
    TOOL_TRACE_SEARCH,
    ToolOutput,
    ToolRecord,
)
from test_resolution.ports.artifacts import ArtifactStore
from test_resolution.ports.evidence import EvidenceRecord, EvidenceStore
from test_resolution.ports.mcp import McpCallResult
from test_resolution.ports.repository import WorkflowStore

_LOG_KINDS: frozenset[EvidenceKind] = frozenset(
    {
        EvidenceKind.CONSOLE_LOG,
        EvidenceKind.NETWORK_LOG,
        EvidenceKind.APPLICATION_LOG,
        EvidenceKind.OTHER,
    }
)
_RUNBOOK_SUFFIXES = frozenset({".md", ".txt", ".rst"})
_MAX_RUNBOOK_FILES = 500
_MAX_RUNBOOK_BYTES = 200_000
_MAX_SNIPPET_CHARS = 4_000
_MAX_SOURCE_CHARS = 512
_MAX_TRACE_ENTRIES = 50
_MAX_TRACE_ENTRY_BYTES = 2_000_000
_MAX_TRACE_TOTAL_BYTES = 8_000_000
_TRACE_SUFFIXES = (".trace", ".network", ".jsonl", ".ndjson", ".log", ".txt")


class LocalMcpClient:
    """Deterministic, read-only MCP tool server bound to collected evidence."""

    def __init__(
        self,
        *,
        evidence_store: EvidenceStore,
        artifact_store: ArtifactStore,
        settings: Settings,
        workflow_store: WorkflowStore | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._evidence_store = evidence_store
        self._artifact_store = artifact_store
        self._settings = settings
        self._workflow_store = workflow_store
        self._runbook_root = Path(settings.runbook_root).resolve()
        self._repository_root = Path(settings.repository_workspace_root).resolve()
        self._clock = clock or (lambda: datetime.now(UTC))

    async def call_tool(
        self,
        *,
        execution_id: UUID,
        server: str,
        tool: str,
        arguments: Mapping[str, Any],
    ) -> McpCallResult:
        if server != LOCAL_SERVER:
            msg = "the requested MCP server is not the approved local adapter"
            raise ToolPermanentError(msg)
        handler = _HANDLERS.get(tool)
        if handler is None:
            msg = "the requested tool is not implemented by the approved adapter"
            raise ToolPermanentError(msg)
        try:
            output = await handler(self, execution_id, arguments)
        except (ToolPermanentError, ToolTransientError):
            raise
        except OSError as exc:
            msg = "the tool source could not be read"
            raise ToolTransientError(msg) from exc
        except Exception as exc:  # adapter bug: fail closed, never leak content
            msg = "the tool could not complete the request"
            raise ToolPermanentError(msg) from exc
        return McpCallResult(
            server=server,
            tool=tool,
            payload=output.model_dump(mode="json"),
        )

    async def aclose(self) -> None:
        return None

    async def _text_evidence(self, execution_id: UUID) -> list[tuple[EvidenceRecord, str]]:
        records = await self._evidence_store.list_for_execution(execution_id)
        now = self._clock()
        loaded: list[tuple[EvidenceRecord, str]] = []
        for record in records:
            if not is_text_kind(record.kind):
                continue
            if record.redaction_status is RedactionStatus.FAILED:
                continue
            if record.expires_at is not None and record.expires_at <= now:
                continue
            data = await self._artifact_store.get(record.storage_key)
            if data is None:
                continue
            if b"\x00" in data:
                # Text evidence must never contain binary payloads, even when
                # the bytes happen to decode as UTF-8.
                continue
            if hashlib.sha256(data).hexdigest() != record.content_hash:
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            loaded.append((record, text))
        return loaded

    async def _playwright_snapshot(
        self,
        execution_id: UUID,
        arguments: Mapping[str, Any],
    ) -> ToolOutput:
        evidence_id = arguments.get("evidence_id")
        records: list[ToolRecord] = []
        truncated = False
        for record, text in await self._text_evidence(execution_id):
            if evidence_id is not None and str(record.id) != evidence_id:
                continue
            if len(text) > _MAX_SNIPPET_CHARS:
                truncated = True
            records.append(
                ToolRecord(
                    source=f"evidence:{record.id}",
                    snippet=text[:_MAX_SNIPPET_CHARS],
                )
            )
            if len(records) >= 5:
                truncated = True
                break
        summary = (
            f"Read {len(records)} text evidence snapshot(s)."
            if records
            else "No text snapshot evidence is available for this execution."
        )
        return ToolOutput(summary=summary, records=records, truncated=truncated)

    async def _log_search(
        self,
        execution_id: UUID,
        arguments: Mapping[str, Any],
    ) -> ToolOutput:
        query = str(arguments["query"])
        limit = int(arguments.get("limit", 20))
        needle = query.casefold()
        records: list[ToolRecord] = []
        truncated = False
        for record, text in await self._text_evidence(execution_id):
            if record.kind not in _LOG_KINDS:
                continue
            for line_number, line in enumerate(text.splitlines(), start=1):
                if needle not in line.casefold():
                    continue
                if len(line) > _MAX_SNIPPET_CHARS:
                    truncated = True
                records.append(
                    ToolRecord(
                        source=f"evidence:{record.id}",
                        line=line_number,
                        snippet=line.strip()[:_MAX_SNIPPET_CHARS] or "[blank line]",
                    )
                )
                if len(records) >= limit:
                    truncated = True
                    return ToolOutput(
                        summary=f"Found {len(records)} matching log line(s).",
                        records=records,
                        truncated=truncated,
                    )
        summary = (
            f"Found {len(records)} matching log line(s)."
            if records
            else "No matching log lines were found."
        )
        return ToolOutput(summary=summary, records=records, truncated=truncated)

    async def _trace_search(
        self,
        execution_id: UUID,
        arguments: Mapping[str, Any],
    ) -> ToolOutput:
        query = str(arguments["query"])
        limit = int(arguments.get("limit", 20))
        needle = query.casefold()
        now = self._clock()
        records: list[ToolRecord] = []
        truncated = False
        for record in await self._evidence_store.list_for_execution(execution_id):
            if record.kind is not EvidenceKind.TRACE:
                continue
            if record.redaction_status is RedactionStatus.FAILED:
                continue
            if record.expires_at is not None and record.expires_at <= now:
                continue
            data = await self._artifact_store.get(record.storage_key)
            if data is None:
                continue
            if hashlib.sha256(data).hexdigest() != record.content_hash:
                continue
            try:
                archive = zipfile.ZipFile(io.BytesIO(data))
            except zipfile.BadZipFile:
                # A malformed trace is untrusted input, not an adapter failure.
                truncated = True
                continue
            with archive:
                entries = archive.infolist()
                if len(entries) > _MAX_TRACE_ENTRIES:
                    truncated = True
                scanned = 0
                for info in entries[:_MAX_TRACE_ENTRIES]:
                    if info.is_dir() or not info.filename.lower().endswith(_TRACE_SUFFIXES):
                        continue
                    if info.flag_bits & 0x1:  # encrypted entries are never read
                        continue
                    if scanned >= _MAX_TRACE_TOTAL_BYTES:
                        truncated = True
                        break
                    try:
                        with archive.open(info) as handle:
                            payload = handle.read(_MAX_TRACE_ENTRY_BYTES + 1)
                    except (OSError, RuntimeError, NotImplementedError, zipfile.BadZipFile):
                        continue
                    if len(payload) > _MAX_TRACE_ENTRY_BYTES:
                        truncated = True
                    payload = payload[:_MAX_TRACE_ENTRY_BYTES]
                    payload = payload[: _MAX_TRACE_TOTAL_BYTES - scanned]
                    scanned += len(payload)
                    if b"\x00" in payload:
                        continue
                    try:
                        text = payload.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                    source = f"evidence:{record.id}:{info.filename}"[:_MAX_SOURCE_CHARS]
                    for line_number, line in enumerate(text.splitlines(), start=1):
                        if needle not in line.casefold():
                            continue
                        if len(line) > _MAX_SNIPPET_CHARS:
                            truncated = True
                        records.append(
                            ToolRecord(
                                source=source,
                                line=line_number,
                                snippet=line.strip()[:_MAX_SNIPPET_CHARS] or "[blank line]",
                            )
                        )
                        if len(records) >= limit:
                            return ToolOutput(
                                summary=f"Found {len(records)} matching trace line(s).",
                                records=records,
                                truncated=True,
                            )
        summary = (
            f"Found {len(records)} matching trace line(s)."
            if records
            else "No matching trace lines were found."
        )
        return ToolOutput(summary=summary, records=records, truncated=truncated)

    async def _runbook_search(
        self,
        execution_id: UUID,
        arguments: Mapping[str, Any],
    ) -> ToolOutput:
        del execution_id  # runbooks are repository-wide, not execution-scoped
        query = str(arguments["query"])
        limit = int(arguments.get("limit", 5))
        needle = query.casefold()
        records: list[ToolRecord] = []
        truncated = False
        for path in self._runbook_files():
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for line_number, line in enumerate(text.splitlines(), start=1):
                if needle not in line.casefold():
                    continue
                if len(line) > _MAX_SNIPPET_CHARS:
                    truncated = True
                source = path.relative_to(self._runbook_root).as_posix()[:_MAX_SOURCE_CHARS]
                records.append(
                    ToolRecord(
                        source=source,
                        line=line_number,
                        snippet=line.strip()[:_MAX_SNIPPET_CHARS] or "[blank line]",
                    )
                )
                if len(records) >= limit:
                    return ToolOutput(
                        summary=f"Found {len(records)} matching runbook line(s).",
                        records=records,
                        truncated=True,
                    )
        summary = (
            f"Found {len(records)} matching runbook line(s)."
            if records
            else "No matching runbook lines were found."
        )
        return ToolOutput(summary=summary, records=records, truncated=truncated)

    async def _repo_read_file(
        self,
        execution_id: UUID,
        arguments: Mapping[str, Any],
    ) -> ToolOutput:
        del execution_id  # repository reads are not execution-scoped
        raw_path = str(arguments["path"])
        max_bytes = int(arguments.get("max_bytes", 64_000))
        candidate = self._safe_repository_path(raw_path)
        if not candidate.is_file():
            msg = "the requested repository file does not exist"
            raise ToolPermanentError(msg)
        if candidate.is_symlink():
            msg = "symlinks are not allowed in the repository workspace"
            raise ToolPermanentError(msg)
        with candidate.open("rb") as handle:
            data = handle.read(max_bytes + 1)
        truncated = len(data) > max_bytes
        data = data[:max_bytes]
        if b"\x00" in data:
            msg = "binary files are not allowed"
            raise ToolPermanentError(msg)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            msg = "the requested file is not UTF-8 text"
            raise ToolPermanentError(msg) from exc
        if len(text) > _MAX_SNIPPET_CHARS:
            truncated = True
        return ToolOutput(
            summary=f"Read {len(data)} byte(s) from '{raw_path}'.",
            records=[
                ToolRecord(
                    source=raw_path,
                    snippet=text[:_MAX_SNIPPET_CHARS] or "[empty file]",
                )
            ],
            truncated=truncated,
        )

    async def _playwright_screenshot(
        self,
        execution_id: UUID,
        arguments: Mapping[str, Any],
    ) -> ToolOutput:
        evidence_id = arguments.get("evidence_id")
        now = self._clock()
        records: list[ToolRecord] = []
        truncated = False
        for record in await self._evidence_store.list_for_execution(execution_id):
            if record.kind is not EvidenceKind.SCREENSHOT:
                continue
            if evidence_id is not None and str(record.id) != evidence_id:
                continue
            if record.redaction_status is RedactionStatus.FAILED:
                continue
            if record.expires_at is not None and record.expires_at <= now:
                continue
            snippet = (
                f"{record.mime_type}; {record.size_bytes} byte(s); "
                f"sha256={record.content_hash}; redaction={record.redaction_status.value}"
            )[:_MAX_SNIPPET_CHARS]
            records.append(ToolRecord(source=f"evidence:{record.id}", snippet=snippet))
            if len(records) >= 5:
                truncated = True
                break
        summary = (
            f"Found {len(records)} screenshot artifact(s). Image bytes are not returned; "
            "use the authorized evidence API to view them."
            if records
            else "No screenshot evidence is available for this execution."
        )
        return ToolOutput(summary=summary, records=records, truncated=truncated)

    async def _repo_commit_info(
        self,
        execution_id: UUID,
        arguments: Mapping[str, Any],
    ) -> ToolOutput:
        del arguments
        if self._workflow_store is None:
            msg = "commit inspection requires workflow metadata"
            raise ToolPermanentError(msg)
        event = await self._workflow_store.get_failure_event(execution_id)
        if event is None:
            msg = "commit metadata is not available for this execution"
            raise ToolPermanentError(msg)
        records = [
            ToolRecord(
                source=f"commit:{event.commit_sha}",
                snippet=(
                    f"repository={event.repository}; branch={event.branch}; "
                    f"commit={event.commit_sha}; environment={event.environment}"
                )[:_MAX_SNIPPET_CHARS],
            )
        ]
        now = self._clock()
        truncated = False
        for record in await self._evidence_store.list_for_execution(execution_id):
            if record.kind is not EvidenceKind.COMMIT_DIFF:
                continue
            if record.redaction_status is RedactionStatus.FAILED:
                continue
            if record.expires_at is not None and record.expires_at <= now:
                continue
            snippet = (
                f"commit diff: {record.source_reference}; mime={record.mime_type}; "
                f"bytes={record.size_bytes}; sha256={record.content_hash}"
            )[:_MAX_SNIPPET_CHARS]
            records.append(ToolRecord(source=f"evidence:{record.id}", snippet=snippet))
            if len(records) >= 5:
                truncated = True
                break
        return ToolOutput(
            summary=f"Read commit {event.commit_sha} for {event.repository}.",
            records=records,
            truncated=truncated,
        )

    def _safe_repository_path(self, raw_path: str) -> Path:
        if (
            not raw_path
            or "\x00" in raw_path
            or "\\" in raw_path
            or raw_path.startswith("/")
            or ".." in raw_path.split("/")
        ):
            msg = "the requested repository path is not safe"
            raise ToolPermanentError(msg)
        raw_candidate = self._repository_root / raw_path
        if raw_candidate.is_symlink():
            msg = "symlinks are not allowed in the repository workspace"
            raise ToolPermanentError(msg)
        try:
            candidate = raw_candidate.resolve()
        except (OSError, RuntimeError) as exc:
            msg = "the requested repository path could not be resolved"
            raise ToolPermanentError(msg) from exc
        if not candidate.is_relative_to(self._repository_root):
            msg = "the requested repository path escapes the workspace"
            raise ToolPermanentError(msg)
        # Resolving a path follows symlinks. Reject any symlinked component so a
        # link inside the workspace cannot redirect a read elsewhere.
        probe = self._repository_root
        for part in candidate.relative_to(self._repository_root).parts:
            probe = probe / part
            if probe.is_symlink():
                msg = "symlinks are not allowed in the repository workspace"
                raise ToolPermanentError(msg)
        return candidate

    def _runbook_files(self) -> Iterable[Path]:
        if not self._runbook_root.is_dir():
            return ()
        files: list[Path] = []
        for candidate in sorted(self._runbook_root.rglob("*")):
            if len(files) >= _MAX_RUNBOOK_FILES:
                break
            if candidate.suffix.lower() not in _RUNBOOK_SUFFIXES:
                continue
            if candidate.is_symlink() or not candidate.is_file():
                continue
            try:
                resolved = candidate.resolve()
                if not resolved.is_relative_to(self._runbook_root):
                    continue
                if resolved.stat().st_size > _MAX_RUNBOOK_BYTES:
                    continue
            except OSError:
                continue
            files.append(resolved)
        return files


async def _playwright_snapshot(
    client: LocalMcpClient,
    execution_id: UUID,
    arguments: Mapping[str, Any],
) -> ToolOutput:
    return await client._playwright_snapshot(execution_id, arguments)


async def _playwright_screenshot(
    client: LocalMcpClient,
    execution_id: UUID,
    arguments: Mapping[str, Any],
) -> ToolOutput:
    return await client._playwright_screenshot(execution_id, arguments)


async def _repo_commit_info(
    client: LocalMcpClient,
    execution_id: UUID,
    arguments: Mapping[str, Any],
) -> ToolOutput:
    return await client._repo_commit_info(execution_id, arguments)


async def _log_search(
    client: LocalMcpClient,
    execution_id: UUID,
    arguments: Mapping[str, Any],
) -> ToolOutput:
    return await client._log_search(execution_id, arguments)


async def _trace_search(
    client: LocalMcpClient,
    execution_id: UUID,
    arguments: Mapping[str, Any],
) -> ToolOutput:
    return await client._trace_search(execution_id, arguments)


async def _runbook_search(
    client: LocalMcpClient,
    execution_id: UUID,
    arguments: Mapping[str, Any],
) -> ToolOutput:
    return await client._runbook_search(execution_id, arguments)


async def _repo_read_file(
    client: LocalMcpClient,
    execution_id: UUID,
    arguments: Mapping[str, Any],
) -> ToolOutput:
    return await client._repo_read_file(execution_id, arguments)


_HANDLERS = {
    TOOL_PLAYWRIGHT_SNAPSHOT: _playwright_snapshot,
    TOOL_PLAYWRIGHT_SCREENSHOT: _playwright_screenshot,
    TOOL_LOG_SEARCH: _log_search,
    TOOL_TRACE_SEARCH: _trace_search,
    TOOL_RUNBOOK_SEARCH: _runbook_search,
    TOOL_REPO_READ_FILE: _repo_read_file,
    TOOL_REPO_COMMIT_INFO: _repo_commit_info,
}
