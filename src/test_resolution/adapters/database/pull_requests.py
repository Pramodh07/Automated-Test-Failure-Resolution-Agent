"""PostgreSQL pull-request ledger adapter."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from test_resolution.adapters.database.engine import Database
from test_resolution.adapters.database.models import PullRequest
from test_resolution.domain.enums import PullRequestStatus
from test_resolution.ports.pull_requests import PullRequestRecord


def _to_record(row: PullRequest) -> PullRequestRecord:
    return PullRequestRecord(
        id=row.id,
        execution_id=row.execution_id,
        patch_id=row.patch_id,
        provider=row.provider,
        repository=row.repository,
        base_branch=row.base_branch,
        head_branch=row.head_branch,
        external_id=row.external_id,
        number=row.number,
        url=row.url,
        title=row.title,
        body=row.body,
        body_hash=row.body_hash,
        status=PullRequestStatus(row.status),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class SqlAlchemyPullRequestStore:
    """Durable duplicate-prevention ledger backed by PostgreSQL."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def add(self, record: PullRequestRecord) -> PullRequestRecord:
        async with self._database.session() as session:
            session.add(
                PullRequest(
                    id=record.id,
                    execution_id=record.execution_id,
                    patch_id=record.patch_id,
                    provider=record.provider,
                    repository=record.repository,
                    base_branch=record.base_branch,
                    head_branch=record.head_branch,
                    external_id=record.external_id,
                    number=record.number,
                    url=record.url,
                    title=record.title,
                    body=record.body,
                    body_hash=record.body_hash,
                    status=record.status,
                    created_at=record.created_at,
                    updated_at=record.updated_at,
                )
            )
            await session.flush()
        return record

    async def get(self, execution_id: UUID, pull_request_id: UUID) -> PullRequestRecord | None:
        async with self._database.session() as session:
            row = await session.scalar(
                select(PullRequest).where(
                    PullRequest.id == pull_request_id,
                    PullRequest.execution_id == execution_id,
                )
            )
            return _to_record(row) if row is not None else None

    async def find_by_head(
        self,
        *,
        provider: str,
        repository: str,
        head_branch: str,
    ) -> PullRequestRecord | None:
        async with self._database.session() as session:
            row = await session.scalar(
                select(PullRequest).where(
                    PullRequest.provider == provider,
                    PullRequest.repository == repository,
                    PullRequest.head_branch == head_branch,
                )
            )
            return _to_record(row) if row is not None else None

    async def list_for_execution(self, execution_id: UUID) -> list[PullRequestRecord]:
        async with self._database.session() as session:
            rows = (
                await session.scalars(
                    select(PullRequest)
                    .where(PullRequest.execution_id == execution_id)
                    .order_by(PullRequest.created_at, PullRequest.id)
                )
            ).all()
            return [_to_record(row) for row in rows]
