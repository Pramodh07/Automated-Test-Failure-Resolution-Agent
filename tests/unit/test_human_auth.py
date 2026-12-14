"""Signed reviewer assertions, role checks and origin enforcement."""

from __future__ import annotations

import time

import pytest
from fastapi import HTTPException
from pydantic import SecretStr
from starlette.requests import Request

from test_resolution.api.dependencies import (
    get_human_actor,
    require_trusted_origin,
)
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.human_auth import (
    ReviewerAssertionError,
    issue_assertion,
    verify_assertion,
)

SECRET = "reviewer-assertion-secret"
ISSUER = "bank-auth-proxy"
AUDIENCE = "test-resolution-agent"
ROLE = "test-resolution-approver"
NOW = 1_800_000_000


def _token(
    *,
    subject: str = "alice.reviewer",
    roles: tuple[str, ...] = (ROLE,),
    issuer: str = ISSUER,
    audience: str = AUDIENCE,
    now: int = NOW,
    lifetime_seconds: int = 120,
    secret: str = SECRET,
) -> str:
    return issue_assertion(
        secret=secret,
        subject=subject,
        roles=roles,
        issuer=issuer,
        audience=audience,
        now=now,
        lifetime_seconds=lifetime_seconds,
    )


def _verify(token: str, *, now: int = NOW, max_age_seconds: int = 300) -> object:
    return verify_assertion(
        token,
        secret=SECRET,
        issuer=ISSUER,
        audience=AUDIENCE,
        required_role=ROLE,
        max_age_seconds=max_age_seconds,
        now=now,
    )


def _request(headers: dict[str, str]) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/executions/x/decision",
            "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
        }
    )


def _local_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "app_env": AppEnvironment.LOCAL,
        "human_assertion_issuer": ISSUER,
        "human_assertion_audience": AUDIENCE,
        "human_required_role": ROLE,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def _staging_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "app_env": AppEnvironment.STAGING,
        "ci_webhook_secret": SecretStr("webhook"),
        "api_auth_token": SecretStr("api"),
        "api_evidence_read_token": SecretStr("evidence"),
        "git_allowed_repositories": "bank/example-checkout",
        "git_allowed_branches": "main",
        "human_assertion_issuer": ISSUER,
        "human_assertion_audience": AUDIENCE,
        "human_required_role": ROLE,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def test_assertion_round_trip_returns_verified_claims() -> None:
    verified = _verify(_token())

    assert verified.subject == "alice.reviewer"  # type: ignore[attr-defined]
    assert verified.roles == (ROLE,)  # type: ignore[attr-defined]


def test_assertion_rejects_a_wrong_signature() -> None:
    with pytest.raises(ReviewerAssertionError, match="signature"):
        _verify(_token(secret="different-secret"))


def test_assertion_rejects_an_expired_token() -> None:
    with pytest.raises(ReviewerAssertionError, match="expired"):
        _verify(_token(now=NOW - 200))


def test_assertion_rejects_a_token_older_than_policy() -> None:
    with pytest.raises(ReviewerAssertionError, match="too old"):
        _verify(_token(now=NOW - 301, lifetime_seconds=350), max_age_seconds=300)


def test_assertion_rejects_a_future_issue_time() -> None:
    with pytest.raises(ReviewerAssertionError, match="future"):
        _verify(_token(now=NOW + 120))


def test_assertion_rejects_an_excessive_lifetime() -> None:
    with pytest.raises(ReviewerAssertionError, match="lifetime"):
        _verify(_token(lifetime_seconds=900), max_age_seconds=300)


@pytest.mark.parametrize(
    "token",
    [
        _token(issuer="other-proxy"),
        _token(audience="other-service"),
        _token(roles=("viewer",)),
    ],
)
def test_assertion_rejects_untrusted_claims(token: str) -> None:
    with pytest.raises(ReviewerAssertionError):
        _verify(token)


def test_assertion_rejects_a_reserved_subject() -> None:
    with pytest.raises(ReviewerAssertionError, match="subject"):
        _verify(_token(subject="service:agent"))


def test_assertion_rejects_malformed_tokens() -> None:
    for token in ("", "only-one-part", "a.b.c", "!!!.???"):
        with pytest.raises(ReviewerAssertionError):
            _verify(token)


def test_dependency_accepts_a_signed_assertion() -> None:
    settings = _local_settings(human_assertion_secret=SecretStr(SECRET))
    request = _request({"x-human-assertion": _token(now=int(time.time()))})

    actor = get_human_actor(request, settings)

    assert actor == "alice.reviewer"


def test_dependency_rejects_a_missing_assertion_when_configured() -> None:
    settings = _local_settings(human_assertion_secret=SecretStr(SECRET))
    request = _request({"x-human-actor": "alice.reviewer"})

    with pytest.raises(HTTPException) as raised:
        get_human_actor(request, settings)

    assert raised.value.status_code == 401


def test_dependency_requires_an_assertion_outside_local_test() -> None:
    settings = _staging_settings()
    request = _request({"x-human-actor": "alice.reviewer"})

    with pytest.raises(HTTPException) as raised:
        get_human_actor(request, settings)

    assert raised.value.status_code == 401


def test_dependency_allows_the_header_only_in_local_test() -> None:
    settings = _local_settings()
    request = _request({"x-human-actor": "alice.reviewer"})

    assert get_human_actor(request, settings) == "alice.reviewer"


def test_dependency_rejects_a_bad_assertion() -> None:
    settings = _local_settings(human_assertion_secret=SecretStr(SECRET))
    request = _request({"x-human-assertion": "not-a-token"})

    with pytest.raises(HTTPException) as raised:
        get_human_actor(request, settings)

    assert raised.value.status_code == 403


def test_origin_allowlist_accepts_a_reviewed_origin() -> None:
    settings = _local_settings(
        human_allowed_origins="https://review.example.test",
    )
    require_trusted_origin(_request({"origin": "https://review.example.test"}), settings)


def test_origin_allowlist_rejects_an_unknown_origin() -> None:
    settings = _local_settings(
        human_allowed_origins="https://review.example.test",
    )

    with pytest.raises(HTTPException) as raised:
        require_trusted_origin(_request({"origin": "https://evil.example.test"}), settings)

    assert raised.value.status_code == 403


def test_origin_check_allows_non_browser_clients_without_origin() -> None:
    settings = _local_settings()
    require_trusted_origin(_request({}), settings)


def test_staging_human_decisions_require_assertion_secret_and_origins() -> None:
    from pydantic import ValidationError

    base = {
        "human_decisions_enabled": True,
        "human_decision_token": SecretStr("decision"),
    }
    with pytest.raises(ValidationError, match="HUMAN_ASSERTION_SECRET"):
        _staging_settings(**base)
    with pytest.raises(ValidationError, match="HUMAN_ALLOWED_ORIGINS"):
        _staging_settings(
            **base,
            human_assertion_secret=SecretStr(SECRET),
        )


def test_staging_accepts_a_complete_human_auth_configuration() -> None:
    settings = _staging_settings(
        human_decisions_enabled=True,
        human_decision_token=SecretStr("decision"),
        human_assertion_secret=SecretStr(SECRET),
        human_allowed_origins="https://review.example.test",
    )

    assert settings.human_allowed_origin_list == ("https://review.example.test",)


def test_origin_validator_rejects_a_path_and_plain_remote_http() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="HUMAN_ALLOWED_ORIGINS"):
        _local_settings(human_allowed_origins="https://review.example.test/app")
    with pytest.raises(ValidationError, match="localhost"):
        _local_settings(human_allowed_origins="http://review.example.test")
