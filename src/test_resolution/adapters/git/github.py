"""GitHub pull-request adapter.

The adapter can only list open pull requests and open a new draft pull request.
It has no merge, approve, close, force-push or branch-protection call. Every
request is authenticated, the repository and branch must already be on the
reviewed allowlists, and errors expose a status code only, never a token or a
response body.
"""

from __future__ import annotations

from typing import Any

import httpx2

from test_resolution.config.settings import Settings
from test_resolution.domain.errors import PullRequestProviderError
from test_resolution.domain.policies import (
    BranchNotAllowedError,
    RepositoryNotAllowedError,
    ensure_branch_allowed,
    ensure_repository_allowed,
)
from test_resolution.ports.pull_requests import PullRequestRef

_ACCEPT = "application/vnd.github+json"
_API_VERSION = "2022-11-28"


def _ref_from_payload(payload: Any) -> PullRequestRef:
    if not isinstance(payload, dict):
        msg = "the GitHub provider returned an unexpected pull-request envelope"
        raise PullRequestProviderError(msg)
    identifier = payload.get("id")
    number = payload.get("number")
    url = payload.get("html_url")
    if not isinstance(identifier, int) or not isinstance(number, int) or not isinstance(url, str):
        msg = "the GitHub provider returned an incomplete pull request"
        raise PullRequestProviderError(msg)
    if not url.startswith("https://"):
        msg = "the GitHub provider returned a non-https pull-request URL"
        raise PullRequestProviderError(msg)
    return PullRequestRef(external_id=str(identifier), number=number, url=url)


class GitHubPullRequestProvider:
    """Reviewed GitHub REST integration with create-only capability."""

    def __init__(
        self,
        *,
        settings: Settings,
        client: httpx2.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._base = settings.git_api_base
        self._token = settings.git_api_token.get_secret_value()
        self._client = client or httpx2.AsyncClient(timeout=settings.git_api_timeout_seconds)

    @property
    def name(self) -> str:
        return "github"

    async def aclose(self) -> None:
        await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        return {
            "accept": _ACCEPT,
            "authorization": f"Bearer {self._token}",
            "x-github-api-version": _API_VERSION,
        }

    def _ensure_allowed(self, repository: str, branch: str) -> None:
        try:
            ensure_repository_allowed(repository, self._settings.git_allowed_repositories_list)
            ensure_branch_allowed(branch, self._settings.git_allowed_branches_list)
        except (RepositoryNotAllowedError, BranchNotAllowedError) as exc:
            msg = "the repository or branch is not on the pull-request allowlist"
            raise PullRequestProviderError(msg) from exc

    async def _get_open(
        self,
        *,
        repository: str,
        head_branch: str,
    ) -> list[dict[str, Any]]:
        owner = repository.split("/", 1)[0]
        try:
            response = await self._client.get(
                f"{self._base}/repos/{repository}/pulls",
                headers=self._headers(),
                params={"head": f"{owner}:{head_branch}", "state": "open", "per_page": "10"},
            )
        except (httpx2.TimeoutException, httpx2.TransportError) as exc:
            msg = "the GitHub provider is unavailable"
            raise PullRequestProviderError(msg) from exc
        if response.status_code != 200:
            msg = f"the GitHub provider rejected the lookup ({response.status_code})"
            raise PullRequestProviderError(msg)
        payload = _json(response)
        if not isinstance(payload, list):
            msg = "the GitHub provider returned an unexpected lookup envelope"
            raise PullRequestProviderError(msg)
        return [item for item in payload if isinstance(item, dict)]

    async def find_open(self, *, repository: str, head_branch: str) -> PullRequestRef | None:
        self._ensure_allowed(repository, head_branch)
        for item in await self._get_open(repository=repository, head_branch=head_branch):
            head = item.get("head")
            if isinstance(head, dict) and head.get("ref") == head_branch:
                return _ref_from_payload(item)
        return None

    async def create(
        self,
        *,
        repository: str,
        base_branch: str,
        head_branch: str,
        title: str,
        body: str,
    ) -> PullRequestRef:
        self._ensure_allowed(repository, head_branch)
        try:
            response = await self._client.post(
                f"{self._base}/repos/{repository}/pulls",
                headers=self._headers(),
                json={
                    "title": title,
                    "head": head_branch,
                    "base": base_branch,
                    "body": body,
                    "draft": True,
                },
            )
        except (httpx2.TimeoutException, httpx2.TransportError) as exc:
            msg = "the GitHub provider is unavailable"
            raise PullRequestProviderError(msg) from exc
        if response.status_code in {200, 201}:
            return _ref_from_payload(_json(response))
        if response.status_code == 422:
            existing = await self.find_open(repository=repository, head_branch=head_branch)
            if existing is not None:
                return existing
        msg = f"the GitHub provider rejected the pull request ({response.status_code})"
        raise PullRequestProviderError(msg)


def _json(response: Any) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        msg = "the GitHub provider returned an unreadable response"
        raise PullRequestProviderError(msg) from exc
