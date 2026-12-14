"""GitLab merge-request adapter.

Like the GitHub adapter, this has create-only capability: list open merge
requests and open one draft merge request. There is no accept, merge, close or
protected-branch override call. Repository and branch allowlists are re-checked
at the adapter boundary even though the application already enforces them.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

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


def _ref_from_payload(payload: Any) -> PullRequestRef:
    if not isinstance(payload, dict):
        msg = "the GitLab provider returned an unexpected merge-request envelope"
        raise PullRequestProviderError(msg)
    identifier = payload.get("id")
    number = payload.get("iid")
    url = payload.get("web_url")
    if not isinstance(identifier, int) or not isinstance(number, int) or not isinstance(url, str):
        msg = "the GitLab provider returned an incomplete merge request"
        raise PullRequestProviderError(msg)
    if not url.startswith("https://"):
        msg = "the GitLab provider returned a non-https merge-request URL"
        raise PullRequestProviderError(msg)
    return PullRequestRef(external_id=str(identifier), number=number, url=url)


class GitLabPullRequestProvider:
    """Reviewed GitLab REST integration with create-only capability."""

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
        return "gitlab"

    async def aclose(self) -> None:
        await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        return {
            "accept": "application/json",
            "private-token": self._token,
        }

    def _ensure_allowed(self, repository: str, branch: str) -> None:
        try:
            ensure_repository_allowed(repository, self._settings.git_allowed_repositories_list)
            ensure_branch_allowed(branch, self._settings.git_allowed_branches_list)
        except (RepositoryNotAllowedError, BranchNotAllowedError) as exc:
            msg = "the repository or branch is not on the pull-request allowlist"
            raise PullRequestProviderError(msg) from exc

    def _project_path(self, repository: str) -> str:
        return f"{self._base}/projects/{quote(repository, safe='')}/merge_requests"

    async def find_open(self, *, repository: str, head_branch: str) -> PullRequestRef | None:
        self._ensure_allowed(repository, head_branch)
        try:
            response = await self._client.get(
                self._project_path(repository),
                headers=self._headers(),
                params={"source_branch": head_branch, "state": "opened", "per_page": "10"},
            )
        except (httpx2.TimeoutException, httpx2.TransportError) as exc:
            msg = "the GitLab provider is unavailable"
            raise PullRequestProviderError(msg) from exc
        if response.status_code != 200:
            msg = f"the GitLab provider rejected the lookup ({response.status_code})"
            raise PullRequestProviderError(msg)
        payload = _json(response)
        if not isinstance(payload, list):
            msg = "the GitLab provider returned an unexpected lookup envelope"
            raise PullRequestProviderError(msg)
        for item in payload:
            if isinstance(item, dict) and item.get("source_branch") == head_branch:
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
        draft_title = title if title.lower().startswith("draft:") else f"Draft: {title}"
        try:
            response = await self._client.post(
                self._project_path(repository),
                headers=self._headers(),
                json={
                    "source_branch": head_branch,
                    "target_branch": base_branch,
                    "title": draft_title,
                    "description": body,
                    "remove_source_branch": True,
                },
            )
        except (httpx2.TimeoutException, httpx2.TransportError) as exc:
            msg = "the GitLab provider is unavailable"
            raise PullRequestProviderError(msg) from exc
        if response.status_code in {200, 201}:
            return _ref_from_payload(_json(response))
        if response.status_code in {400, 409}:
            existing = await self.find_open(repository=repository, head_branch=head_branch)
            if existing is not None:
                return existing
        msg = f"the GitLab provider rejected the merge request ({response.status_code})"
        raise PullRequestProviderError(msg)


def _json(response: Any) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        msg = "the GitLab provider returned an unreadable response"
        raise PullRequestProviderError(msg) from exc
