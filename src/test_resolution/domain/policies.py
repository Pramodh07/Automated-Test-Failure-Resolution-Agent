"""Deterministic policy checks applied at ingestion and workflow boundaries."""

from __future__ import annotations

from collections.abc import Sequence


class RepositoryNotAllowedError(PermissionError):
    """The repository is not on the explicit ingestion allowlist."""


class BranchNotAllowedError(PermissionError):
    """The branch is not on the explicit ingestion allowlist."""


def ensure_repository_allowed(repository: str, allowlist: Sequence[str]) -> None:
    """Fail closed unless ``repository`` exactly matches an allowlist entry.

    An empty allowlist denies everything. Development environments must set
    ``GIT_ALLOWED_REPOSITORIES`` explicitly rather than relying on an implicit
    allow-all fallback.
    """

    if repository not in allowlist:
        msg = "repository is not on the ingestion allowlist"
        raise RepositoryNotAllowedError(msg)


def ensure_branch_allowed(branch: str, allowlist: Sequence[str]) -> None:
    """Fail closed unless ``branch`` matches an allowlist entry.

    Entries are exact branch names, or a prefix ending in ``/*`` which matches
    that namespace only (for example ``feature/*``). No other wildcard syntax is
    accepted, and an empty allowlist denies every branch.
    """

    for pattern in allowlist:
        if pattern.endswith("/*"):
            if branch.startswith(pattern[:-1]):
                return
        elif branch == pattern:
            return
    msg = "branch is not on the ingestion allowlist"
    raise BranchNotAllowedError(msg)
