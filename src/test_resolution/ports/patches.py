"""Durable patch persistence port.

Large diffs live in object storage. The database row stores the structured plan,
policy decision, hashes, bounded statistics and sandbox lifecycle markers only.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from test_resolution.domain.enums import PatchPolicyStatus, RiskLevel, ValidationStatus
from test_resolution.domain.patches import PatchPlan


@dataclass(frozen=True, slots=True)
class PatchRecord:
    """One proposed patch and its lifecycle."""

    id: UUID
    execution_id: UUID
    base_commit_sha: str
    branch_name: str
    diff_storage_key: str
    diff_hash: str
    plan: PatchPlan
    policy_status: PatchPolicyStatus
    risk_level: RiskLevel
    policy_reasons: tuple[str, ...]
    protected_categories: tuple[str, ...]
    changed_files: tuple[str, ...]
    lines_added: int
    lines_removed: int
    created_at: datetime
    validation_status: ValidationStatus = ValidationStatus.PENDING
    sandbox_reference: str | None = None
    base_tree_hash: str | None = None
    applied_at: datetime | None = None
    cleaned_up_at: datetime | None = None


class PatchStore(Protocol):
    """Persistence operations required by patch planning and sandboxing."""

    async def add(self, record: PatchRecord) -> PatchRecord: ...

    async def get(self, execution_id: UUID, patch_id: UUID) -> PatchRecord | None: ...

    async def list_for_execution(self, execution_id: UUID) -> list[PatchRecord]: ...

    async def mark_applied(
        self,
        execution_id: UUID,
        patch_id: UUID,
        *,
        sandbox_reference: str,
        base_tree_hash: str,
        applied_at: datetime,
    ) -> PatchRecord | None: ...

    async def mark_cleaned(
        self,
        execution_id: UUID,
        patch_id: UUID,
        *,
        cleaned_up_at: datetime,
    ) -> PatchRecord | None: ...

    async def set_validation_status(
        self,
        execution_id: UUID,
        patch_id: UUID,
        *,
        status: ValidationStatus,
    ) -> PatchRecord | None: ...
