"""Approved deterministic source-control adapters."""

from __future__ import annotations

import hashlib

from test_resolution.ports.pull_requests import PullRequestRef


class MockPullRequestProvider:
    """Deterministic in-memory provider for local and test deployments.

    It models only the two operations the workflow needs: find an open PR for a
    stable head branch and create one. It never merges, closes or approves.
    """

    def __init__(self) -> None:
        self._created: dict[tuple[str, str], PullRequestRef] = {}
        self.create_calls = 0

    @property
    def name(self) -> str:
        return "mock"

    async def find_open(self, *, repository: str, head_branch: str) -> PullRequestRef | None:
        return self._created.get((repository, head_branch))

    async def create(
        self,
        *,
        repository: str,
        base_branch: str,
        head_branch: str,
        title: str,
        body: str,
    ) -> PullRequestRef:
        del base_branch, title, body
        key = (repository, head_branch)
        existing = self._created.get(key)
        if existing is not None:
            return existing
        digest = hashlib.sha256(f"{repository}\x00{head_branch}".encode()).hexdigest()
        number = int(digest[:8], 16) % 9_000 + 1_000
        reference = PullRequestRef(
            external_id=f"mock-pr-{digest[:16]}",
            number=number,
            url=f"https://git.example.invalid/{repository}/pull/{number}",
        )
        self._created[key] = reference
        self.create_calls += 1
        return reference
