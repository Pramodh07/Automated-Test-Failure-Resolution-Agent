"""PostgreSQL patch metadata adapter.

The unified diff itself is stored as a content-addressed object. This table keeps
the structured plan, effective risk, policy reasons and sandbox lifecycle so a
reviewer can reconstruct exactly what was approved and where it was applied.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select, update

from test_resolution.adapters.database.engine import Database
from test_resolution.adapters.database.models import Patch
from test_resolution.domain.enums import PatchPolicyStatus, RiskLevel, ValidationStatus
from test_resolution.domain.patches import PatchPlan
from test_resolution.ports.patches import PatchRecord


def _to_record(row: Patch) -> PatchRecord:
    return PatchRecord(
        id=row.id,
        execution_id=row.execution_id,
        base_commit_sha=row.base_commit_sha,
        branch_name=row.branch_name,
        diff_storage_key=row.diff_storage_key,
        diff_hash=row.diff_hash,
        plan=PatchPlan.model_validate(row.plan_json),
        policy_status=PatchPolicyStatus(row.policy_status),
        risk_level=RiskLevel(row.risk_level),
        policy_reasons=tuple(row.policy_reasons or ()),
        protected_categories=tuple(row.protected_categories or ()),
        changed_files=tuple(row.changed_files or ()),
        lines_added=row.lines_added,
        lines_removed=row.lines_removed,
        created_at=row.created_at,
        validation_status=ValidationStatus(row.validation_status),
        sandbox_reference=row.sandbox_reference,
        base_tree_hash=row.base_tree_hash,
        applied_at=row.applied_at,
        cleaned_up_at=row.cleaned_up_at,
    )


class SqlAlchemyPatchStore:
    """Durable patch metadata store backed by PostgreSQL."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def add(self, record: PatchRecord) -> PatchRecord:
        plan_json: dict[str, Any] = record.plan.model_dump(mode="json")
        async with self._database.session() as session:
            session.add(
                Patch(
                    id=record.id,
                    execution_id=record.execution_id,
                    base_commit_sha=record.base_commit_sha,
                    branch_name=record.branch_name,
                    diff_storage_key=record.diff_storage_key,
                    diff_hash=record.diff_hash,
                    plan_json=plan_json,
                    policy_status=record.policy_status,
                    risk_level=record.risk_level,
                    policy_reasons=list(record.policy_reasons),
                    protected_categories=list(record.protected_categories),
                    changed_files=list(record.changed_files),
                    lines_added=record.lines_added,
                    lines_removed=record.lines_removed,
                    validation_status=record.validation_status,
                    sandbox_reference=record.sandbox_reference,
                    base_tree_hash=record.base_tree_hash,
                    applied_at=record.applied_at,
                    cleaned_up_at=record.cleaned_up_at,
                    created_at=record.created_at,
                )
            )
            await session.flush()
        return record

    async def get(self, execution_id: UUID, patch_id: UUID) -> PatchRecord | None:
        async with self._database.session() as session:
            row = await session.scalar(
                select(Patch).where(
                    Patch.id == patch_id,
                    Patch.execution_id == execution_id,
                )
            )
            return _to_record(row) if row is not None else None

    async def list_for_execution(self, execution_id: UUID) -> list[PatchRecord]:
        async with self._database.session() as session:
            rows = (
                await session.scalars(
                    select(Patch)
                    .where(Patch.execution_id == execution_id)
                    .order_by(Patch.created_at, Patch.id)
                )
            ).all()
            return [_to_record(row) for row in rows]

    async def mark_applied(
        self,
        execution_id: UUID,
        patch_id: UUID,
        *,
        sandbox_reference: str,
        base_tree_hash: str,
        applied_at: datetime,
    ) -> PatchRecord | None:
        async with self._database.session() as session:
            await session.execute(
                update(Patch)
                .where(Patch.id == patch_id, Patch.execution_id == execution_id)
                .values(
                    sandbox_reference=sandbox_reference,
                    base_tree_hash=base_tree_hash,
                    applied_at=applied_at,
                )
            )
            return await self._get(session, execution_id, patch_id)

    async def mark_cleaned(
        self,
        execution_id: UUID,
        patch_id: UUID,
        *,
        cleaned_up_at: datetime,
    ) -> PatchRecord | None:
        async with self._database.session() as session:
            await session.execute(
                update(Patch)
                .where(Patch.id == patch_id, Patch.execution_id == execution_id)
                .values(cleaned_up_at=cleaned_up_at)
            )
            return await self._get(session, execution_id, patch_id)

    async def set_validation_status(
        self,
        execution_id: UUID,
        patch_id: UUID,
        *,
        status: ValidationStatus,
    ) -> PatchRecord | None:
        async with self._database.session() as session:
            await session.execute(
                update(Patch)
                .where(Patch.id == patch_id, Patch.execution_id == execution_id)
                .values(validation_status=status)
            )
            return await self._get(session, execution_id, patch_id)

    @staticmethod
    async def _get(session: Any, execution_id: UUID, patch_id: UUID) -> PatchRecord | None:
        row = await session.scalar(
            select(Patch).where(
                Patch.id == patch_id,
                Patch.execution_id == execution_id,
            )
        )
        return _to_record(row) if row is not None else None
