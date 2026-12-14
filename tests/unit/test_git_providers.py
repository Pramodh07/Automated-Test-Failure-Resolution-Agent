"""GitHub and GitLab pull-request adapters: create-only behaviour and safety."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx2
import pytest
from pydantic import SecretStr

from test_resolution.adapters.git.github import GitHubPullRequestProvider
from test_resolution.adapters.git.gitlab import GitLabPullRequestProvider
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.errors import PullRequestProviderError

REQUEST_URL = "https://api.github.test/repos/bank/repo/pulls"
GITLAB_URL = "https://gitlab.test/api/v4/projects/bank%2Frepo/merge_requests"


def make_settings(provider: str, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "app_env": AppEnvironment.TEST,
        "git_provider": provider,
        "git_api_token": SecretStr("git-secret-token"),
        "git_api_base_url": (
            "https://api.github.test" if provider == "github" else "https://gitlab.test/api/v4"
        ),
        "git_allowed_repositories": "bank/repo",
        "git_allowed_branches": "feature/*",
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def _client(
    handler: Callable[[httpx2.Request], httpx2.Response],
) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


async def test_github_find_open_returns_the_matching_pull_request() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(
            200,
            json=[
                {
                    "id": 41,
                    "number": 7,
                    "html_url": "https://github.test/bank/repo/pull/7",
                    "head": {"ref": "feature/agent"},
                }
            ],
        )

    provider = GitHubPullRequestProvider(
        settings=make_settings("github"),
        client=_client(handler),
    )

    reference = await provider.find_open(repository="bank/repo", head_branch="feature/agent")

    assert reference is not None
    assert reference.external_id == "41"
    assert reference.number == 7
    assert seen[0].headers["authorization"] == "Bearer git-secret-token"


async def test_github_find_open_ignores_a_different_head() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json=[
                {
                    "id": 41,
                    "number": 7,
                    "html_url": "https://github.test/bank/repo/pull/7",
                    "head": {"ref": "feature/other"},
                }
            ],
        )

    provider = GitHubPullRequestProvider(
        settings=make_settings("github"),
        client=_client(handler),
    )

    assert await provider.find_open(repository="bank/repo", head_branch="feature/agent") is None


async def test_github_create_opens_a_draft_and_returns_the_reference() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx2.Response(
            201,
            json={
                "id": 42,
                "number": 8,
                "html_url": "https://github.test/bank/repo/pull/8",
            },
        )

    provider = GitHubPullRequestProvider(
        settings=make_settings("github"),
        client=_client(handler),
    )

    reference = await provider.create(
        repository="bank/repo",
        base_branch="main",
        head_branch="feature/agent",
        title="Fix failing checkout test",
        body="Evidence-grounded fix.",
    )

    assert reference.number == 8
    assert captured["path"] == "/repos/bank/repo/pulls"
    assert captured["body"] == {
        "title": "Fix failing checkout test",
        "head": "feature/agent",
        "base": "main",
        "body": "Evidence-grounded fix.",
        "draft": True,
    }


async def test_github_create_adopts_an_existing_pull_request_on_conflict() -> None:
    calls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.method)
        if request.method == "POST":
            return httpx2.Response(422, json={"message": "A pull request already exists"})
        return httpx2.Response(
            200,
            json=[
                {
                    "id": 42,
                    "number": 8,
                    "html_url": "https://github.test/bank/repo/pull/8",
                    "head": {"ref": "feature/agent"},
                }
            ],
        )

    provider = GitHubPullRequestProvider(
        settings=make_settings("github"),
        client=_client(handler),
    )

    reference = await provider.create(
        repository="bank/repo",
        base_branch="main",
        head_branch="feature/agent",
        title="Fix",
        body="Body",
    )

    assert reference.number == 8
    assert calls == ["POST", "GET"]


async def test_github_rejects_a_repository_outside_the_allowlist() -> None:
    called = False

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal called
        called = True
        return httpx2.Response(200, json=[])

    provider = GitHubPullRequestProvider(
        settings=make_settings("github"),
        client=_client(handler),
    )

    with pytest.raises(PullRequestProviderError, match="allowlist"):
        await provider.create(
            repository="other/repo",
            base_branch="main",
            head_branch="feature/agent",
            title="Fix",
            body="Body",
        )

    assert called is False


async def test_github_errors_never_include_the_token() -> None:
    provider = GitHubPullRequestProvider(
        settings=make_settings("github"),
        client=_client(lambda request: httpx2.Response(401, json={"message": "bad"})),
    )

    with pytest.raises(PullRequestProviderError) as raised:
        await provider.find_open(repository="bank/repo", head_branch="feature/agent")

    assert "git-secret-token" not in str(raised.value)
    assert "401" in str(raised.value)


async def test_gitlab_find_open_uses_the_encoded_project_path() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(
            200,
            json=[
                {
                    "id": 71,
                    "iid": 5,
                    "web_url": "https://gitlab.test/bank/repo/-/merge_requests/5",
                    "source_branch": "feature/agent",
                }
            ],
        )

    provider = GitLabPullRequestProvider(
        settings=make_settings("gitlab"),
        client=_client(handler),
    )

    reference = await provider.find_open(repository="bank/repo", head_branch="feature/agent")

    assert reference is not None
    assert reference.number == 5
    assert seen[0].url.raw_path.startswith(b"/api/v4/projects/bank%2Frepo/merge_requests")
    assert seen[0].headers["private-token"] == "git-secret-token"


async def test_gitlab_create_opens_a_draft_merge_request() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured["body"] = json.loads(request.content)
        return httpx2.Response(
            201,
            json={
                "id": 72,
                "iid": 6,
                "web_url": "https://gitlab.test/bank/repo/-/merge_requests/6",
            },
        )

    provider = GitLabPullRequestProvider(
        settings=make_settings("gitlab"),
        client=_client(handler),
    )

    reference = await provider.create(
        repository="bank/repo",
        base_branch="main",
        head_branch="feature/agent",
        title="Fix failing test",
        body="Body",
    )

    assert reference.number == 6
    assert captured["body"] == {
        "source_branch": "feature/agent",
        "target_branch": "main",
        "title": "Draft: Fix failing test",
        "description": "Body",
        "remove_source_branch": True,
    }


async def test_gitlab_create_adopts_an_existing_merge_request() -> None:
    calls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.method)
        if request.method == "POST":
            return httpx2.Response(409, json={"message": "exists"})
        return httpx2.Response(
            200,
            json=[
                {
                    "id": 72,
                    "iid": 6,
                    "web_url": "https://gitlab.test/bank/repo/-/merge_requests/6",
                    "source_branch": "feature/agent",
                }
            ],
        )

    provider = GitLabPullRequestProvider(
        settings=make_settings("gitlab"),
        client=_client(handler),
    )

    reference = await provider.create(
        repository="bank/repo",
        base_branch="main",
        head_branch="feature/agent",
        title="Fix",
        body="Body",
    )

    assert reference.number == 6
    assert calls == ["POST", "GET"]


@pytest.mark.parametrize("provider_name", ["github", "gitlab"])
async def test_providers_never_call_a_merge_or_approve_endpoint(provider_name: str) -> None:
    paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.path)
        if request.method == "GET":
            return httpx2.Response(200, json=[])
        return httpx2.Response(
            201,
            json={
                "id": 1,
                "number": 1,
                "iid": 1,
                "html_url": "https://example.test/pr/1",
                "web_url": "https://example.test/pr/1",
            },
        )

    settings = make_settings(provider_name)
    provider: GitHubPullRequestProvider | GitLabPullRequestProvider
    if provider_name == "github":
        provider = GitHubPullRequestProvider(settings=settings, client=_client(handler))
    else:
        provider = GitLabPullRequestProvider(settings=settings, client=_client(handler))

    await provider.find_open(repository="bank/repo", head_branch="feature/agent")
    await provider.create(
        repository="bank/repo",
        base_branch="main",
        head_branch="feature/agent",
        title="Fix",
        body="Body",
    )

    assert paths
    assert all(not path.endswith(("/merge", "/accept", "/approve")) for path in paths)


def test_git_provider_requires_a_token() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="GIT_API_TOKEN"):
        make_settings("github", git_api_token=SecretStr(""))


def test_git_provider_requires_https_outside_local_test() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="https"):
        make_settings(
            "github",
            app_env=AppEnvironment.STAGING,
            ci_webhook_secret=SecretStr("webhook"),
            api_auth_token=SecretStr("api"),
            api_evidence_read_token=SecretStr("evidence"),
            git_api_base_url="http://api.github.test",
        )
