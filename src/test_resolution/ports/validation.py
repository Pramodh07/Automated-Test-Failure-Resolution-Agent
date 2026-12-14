"""Ports for deterministic validation execution and persistence.

The application chooses suites from reviewed configuration and asks a runner to
execute one argv array inside a disposable workspace. It never passes a shell
string. Raw output is redacted and stored as an object; the database keeps only
bounded metadata and a report reference.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from test_resolution.domain.enums import ValidationGate, ValidationStatus
from test_resolution.domain.validation import ValidationSuite
from test_resolution.ports.sandbox import SandboxHandle


@dataclass(frozen=True, slots=True)
class SuiteOutcome:
    """Result of one suite execution, including its redacted report object."""

    suite_name: str
    gate: ValidationGate
    mandatory: bool
    status: ValidationStatus
    started_at: datetime
    completed_at: datetime
    exit_code: int | None
    duration_ms: int
    output_bytes: int
    truncated: bool
    report_reference: str | None
    runner_image_digest: str | None


@dataclass(frozen=True, slots=True)
class ValidationRunRecord:
    """Persisted validation result for one suite attempt."""

    id: UUID
    execution_id: UUID
    patch_id: UUID
    suite_name: str
    gate: ValidationGate
    mandatory: bool
    attempt: int
    status: ValidationStatus
    started_at: datetime
    completed_at: datetime | None
    exit_code: int | None
    duration_ms: int
    output_bytes: int
    truncated: bool
    report_reference: str | None
    runner_image_digest: str | None


class ValidationRunner(Protocol):
    """Execute one reviewed suite inside an isolated disposable workspace."""

    async def run(
        self,
        handle: SandboxHandle,
        suite: ValidationSuite,
        *,
        execution_id: UUID,
        patch_id: UUID,
        attempt: int,
    ) -> SuiteOutcome: ...


class ValidationRunStore(Protocol):
    """Durable validation metadata persistence."""

    async def add(self, record: ValidationRunRecord) -> ValidationRunRecord: ...

    async def list_for_patch(
        self,
        execution_id: UUID,
        patch_id: UUID,
    ) -> list[ValidationRunRecord]: ...

    async def max_attempt(self, execution_id: UUID, patch_id: UUID) -> int: ...
