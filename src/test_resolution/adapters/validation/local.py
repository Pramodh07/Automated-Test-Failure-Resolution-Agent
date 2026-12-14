"""Local deterministic validation runner.

The runner executes one reviewed argv array directly inside a freshly copied
sandbox. It never invokes a shell, never inherits the service's credentials and
never persists unbounded or unredacted output. Production deployments should
replace this adapter with a digest-pinned ephemeral runner image; the port is
identical.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from test_resolution.config.settings import Settings
from test_resolution.domain.enums import ValidationStatus
from test_resolution.domain.redaction import Redactor
from test_resolution.domain.validation import ValidationSuite
from test_resolution.ports.artifacts import ArtifactStore
from test_resolution.ports.sandbox import SandboxHandle
from test_resolution.ports.validation import SuiteOutcome

_ALLOWED_ENVIRONMENT = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "VIRTUAL_ENV",
        "LANG",
        "LC_ALL",
        "TZ",
    }
)
_READ_CHUNK = 65_536
_RUNNER_IDENTITY = "local-disposable-sandbox-v1"


class LocalValidationRunner:
    """Run configured suites with a scrubbed environment and bounded output."""

    def __init__(
        self,
        *,
        settings: Settings,
        artifact_store: ArtifactStore,
    ) -> None:
        self._artifact_store = artifact_store
        self._max_output_bytes = settings.validation_max_output_bytes
        self._runner_image_digest = settings.validation_runner_image_digest or None
        self._redactor = Redactor(enabled=True)

    @property
    def identity(self) -> str:
        return self._runner_image_digest or _RUNNER_IDENTITY

    async def run(
        self,
        handle: SandboxHandle,
        suite: ValidationSuite,
        *,
        execution_id: UUID,
        patch_id: UUID,
        attempt: int,
    ) -> SuiteOutcome:
        started_at = datetime.now(UTC)
        started = time.monotonic()
        environment = self._build_environment(handle.root / ".agent-home")
        try:
            process = await asyncio.create_subprocess_exec(
                *suite.argv,
                cwd=str(handle.root),
                env=environment,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            return await self._record(
                suite,
                status=ValidationStatus.ERROR,
                started_at=started_at,
                started=started,
                exit_code=None,
                output=b"",
                truncated=False,
                execution_id=execution_id,
                patch_id=patch_id,
                attempt=attempt,
            )

        stdout_task = asyncio.create_task(
            self._read_bounded(process.stdout, self._max_output_bytes // 2)
        )
        stderr_task = asyncio.create_task(
            self._read_bounded(process.stderr, self._max_output_bytes // 2)
        )
        timed_out = False
        try:
            exit_code: int | None = await asyncio.wait_for(
                process.wait(),
                timeout=suite.timeout_seconds,
            )
        except TimeoutError:
            timed_out = True
            exit_code = None
            with contextlib.suppress(ProcessLookupError):
                process.kill()

        stdout, stdout_truncated = await self._finish_reader(stdout_task)
        stderr, stderr_truncated = await self._finish_reader(stderr_task)
        if timed_out:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        with contextlib.suppress(Exception):
            await process.wait()

        if timed_out:
            status = ValidationStatus.INCONCLUSIVE
        elif exit_code == 0:
            status = ValidationStatus.PASSED
        else:
            status = ValidationStatus.FAILED

        output = self._combine_output(stdout, stderr)
        return await self._record(
            suite,
            status=status,
            started_at=started_at,
            started=started,
            exit_code=exit_code,
            output=output,
            truncated=stdout_truncated or stderr_truncated or timed_out,
            execution_id=execution_id,
            patch_id=patch_id,
            attempt=attempt,
        )

    async def _read_bounded(
        self,
        stream: asyncio.StreamReader | None,
        limit: int,
    ) -> tuple[bytes, bool]:
        if stream is None:  # pragma: no cover - stdin/stdout are configured
            return b"", False
        kept = bytearray()
        truncated = False
        while True:
            chunk = await stream.read(_READ_CHUNK)
            if not chunk:
                break
            remaining = limit - len(kept)
            if remaining > 0:
                kept.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated = True
        return bytes(kept), truncated

    async def _finish_reader(
        self,
        task: asyncio.Task[tuple[bytes, bool]],
    ) -> tuple[bytes, bool]:
        try:
            return await asyncio.wait_for(task, timeout=5.0)
        except TimeoutError:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            return b"", True

    def _combine_output(self, stdout: bytes, stderr: bytes) -> bytes:
        combined = b"STDOUT\n" + stdout + b"\nSTDERR\n" + stderr
        decoded = combined.decode("utf-8", errors="replace")
        redacted = self._redactor.redact_text(decoded).text.encode("utf-8")
        if len(redacted) > self._max_output_bytes:
            return redacted[: self._max_output_bytes]
        return redacted

    def _build_environment(self, home: Path) -> dict[str, str]:
        home.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            home.chmod(0o700)
        environment = {
            key: value for key, value in os.environ.items() if key in _ALLOWED_ENVIRONMENT
        }
        environment.update(
            {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "TEMP": str(home),
                "TMP": str(home),
                "TMPDIR": str(home),
                "XDG_CACHE_HOME": str(home / ".cache"),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "CI": "1",
                "NO_COLOR": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONHASHSEED": "0",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUNBUFFERED": "1",
            }
        )
        return environment

    async def _record(
        self,
        suite: ValidationSuite,
        *,
        status: ValidationStatus,
        started_at: datetime,
        started: float,
        exit_code: int | None,
        output: bytes,
        truncated: bool,
        execution_id: UUID,
        patch_id: UUID,
        attempt: int,
    ) -> SuiteOutcome:
        stored = output or b"(no output)\n"
        digest = hashlib.sha256(stored).hexdigest()
        key = f"validation/{execution_id}/{patch_id}/{attempt}-{suite.name}-{digest}.log"
        await self._artifact_store.put(key, stored, content_type="text/plain")
        return SuiteOutcome(
            suite_name=suite.name,
            gate=suite.gate,
            mandatory=suite.mandatory,
            status=status,
            started_at=started_at,
            completed_at=datetime.now(UTC),
            exit_code=exit_code,
            duration_ms=max(0, int((time.monotonic() - started) * 1_000)),
            output_bytes=len(stored),
            truncated=truncated,
            report_reference=key,
            runner_image_digest=self._runner_image_digest,
        )
