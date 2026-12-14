"""Unit tests for HTTP dependency helpers that need no live application."""

from __future__ import annotations

import re

import pytest
from fastapi import HTTPException
from pydantic import SecretStr
from starlette.requests import Request

from test_resolution.api.dependencies import get_correlation_id, require_api_token
from test_resolution.config.settings import AppEnvironment, Settings

CORRELATION_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def make_request(
    *, state: dict[str, object] | None = None, headers: dict[str, str] | None = None
) -> Request:
    scope: dict[str, object] = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [
            (name.lower().encode("latin-1"), value.encode("latin-1"))
            for name, value in (headers or {}).items()
        ],
    }
    if state is not None:
        scope["state"] = state
    return Request(scope)


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {"app_env": AppEnvironment.TEST}
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_correlation_id_falls_back_to_a_generated_value() -> None:
    correlation_id = get_correlation_id(make_request(state={}))
    assert CORRELATION_PATTERN.fullmatch(correlation_id)


def test_correlation_id_uses_the_middleware_value() -> None:
    request = make_request(state={"correlation_id": "abc-123"})
    assert get_correlation_id(request) == "abc-123"


def test_missing_correlation_state_still_yields_an_id() -> None:
    assert CORRELATION_PATTERN.fullmatch(get_correlation_id(make_request()))


def test_token_check_is_disabled_when_unconfigured() -> None:
    require_api_token(make_request(), make_settings())


def test_token_check_rejects_missing_or_wrong_credentials() -> None:
    settings = make_settings(api_auth_token=SecretStr("expected-token"))

    with pytest.raises(HTTPException) as missing:
        require_api_token(make_request(), settings)
    assert missing.value.status_code == 401

    with pytest.raises(HTTPException) as wrong:
        require_api_token(make_request(headers={"authorization": "Bearer wrong"}), settings)
    assert wrong.value.status_code == 401

    require_api_token(
        make_request(headers={"authorization": "Bearer expected-token"}),
        settings,
    )
