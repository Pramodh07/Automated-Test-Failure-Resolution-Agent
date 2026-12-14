"""Ports for idempotent pull-request creation.

The store is the durable duplicate-prevention ledger. The provider is the
approved source-control integration; only a deterministic mock adapter is
implemented in this phase, and every other provider fails closed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from test_resolution.domain.enums import PullRequestStatus


@dataclass(frozen=True, slots=True)
class PullRequestRef:
    """Provider-issued identity for one pull request."""

    external_id: str
    number: int
    url: str


@dataclass(frozen=True, slots=True)
class PullRequestRecord:
    """Durable agent-created pull request metadata."""

    id: UUID
    execution_id: UUID
    patch_id: UUID
    provider: str
    repository: str
    base_branch: str
    head_branch: str
    external_id: str
    number: int
    url: str
    title: str
    body: str
    body_hash: str
    status: PullRequestStatus
    created_at: datetime
    updated_at: datetime


class PullRequestStore(Protocol):
    """Durable pull-request ledger with stable branch-based deduplication."""

    async def add(self, record: PullRequestRecord) -> PullRequestRecord: ...

    async def get(self, execution_id: UUID, pull_request_id: UUID) -> PullRequestRecord | None: ...

    async def find_by_head(
        self,
        *,
        provider: str,
        repository: str,
        head_branch: str,
    ) -> PullRequestRecord | None: ...

    async def list_for_execution(self, execution_id: UUID) -> list[PullRequestRecord]: ...


class PullRequestProvider(Protocol):
    """Approved source-control provider integration."""

    @property
    def name(self) -> str: ...

    async def find_open(self, *, repository: str, head_branch: str) -> PullRequestRef | None: ...

    async def create(
        self,
        *,
        repository: str,
        base_branch: str,
        head_branch: str,
        title: str,
        body: str,
    ) -> PullRequestRef: ...
