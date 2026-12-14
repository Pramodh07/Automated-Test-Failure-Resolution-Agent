"""PostgreSQL validation-run metadata adapter."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, select

from test_resolution.adapters.database.engine import Database
from test_resolution.adapters.database.models import ValidationRun
from test_resolution.domain.enums import ValidationGate, ValidationStatus
from test_resolution.ports.validation import ValidationRunRecord


def _to_record(row: ValidationRun) -> ValidationRunRecord:
    return ValidationRunRecord(
        id=row.id,
        execution_id=row.execution_id,
        patch_id=row.patch_id,
        suite_name=row.suite_name,
        gate=ValidationGate(row.gate),
        mandatory=row.mandatory,
        attempt=row.attempt,
        status=ValidationStatus(row.status),
        started_at=row.started_at,
        completed_at=row.completed_at,
        exit_code=row.exit_code,
        duration_ms=row.duration_ms,
        output_bytes=row.output_bytes,
        truncated=row.truncated,
        report_reference=row.report_reference,
        runner_image_digest=row.runner_image_digest,
    )


class SqlAlchemyValidationRunStore:
    """Durable validation metadata store backed by PostgreSQL."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def add(self, record: ValidationRunRecord) -> ValidationRunRecord:
        async with self._database.session() as session:
            session.add(
                ValidationRun(
                    id=record.id,
                    execution_id=record.execution_id,
                    patch_id=record.patch_id,
                    suite_name=record.suite_name,
                    gate=record.gate,
                    mandatory=record.mandatory,
                    attempt=record.attempt,
                    status=record.status,
                    started_at=record.started_at,
                    completed_at=record.completed_at,
                    exit_code=record.exit_code,
                    duration_ms=record.duration_ms,
                    output_bytes=record.output_bytes,
                    truncated=record.truncated,
                    report_reference=record.report_reference,
                    runner_image_digest=record.runner_image_digest,
                )
            )
            await session.flush()
        return record

    async def list_for_patch(
        self,
        execution_id: UUID,
        patch_id: UUID,
    ) -> list[ValidationRunRecord]:
        async with self._database.session() as session:
            rows = (
                await session.scalars(
                    select(ValidationRun)
                    .where(
                        ValidationRun.execution_id == execution_id,
                        ValidationRun.patch_id == patch_id,
                    )
                    .order_by(ValidationRun.attempt, ValidationRun.suite_name)
                )
            ).all()
            return [_to_record(row) for row in rows]

    async def max_attempt(self, execution_id: UUID, patch_id: UUID) -> int:
        async with self._database.session() as session:
            value = await session.scalar(
                select(func.max(ValidationRun.attempt)).where(
                    ValidationRun.execution_id == execution_id,
                    ValidationRun.patch_id == patch_id,
                )
            )
            return int(value or 0)
