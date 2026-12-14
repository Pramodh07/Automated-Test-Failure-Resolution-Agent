"""Unit tests for the mock and OpenAI-compatible provider adapters."""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from test_resolution.adapters.llm.mock import DeterministicMockProvider
from test_resolution.adapters.llm.openai import OpenAIProvider
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.errors import LlmPermanentError, LlmTransientError
from test_resolution.ports.llm import LlmRequest


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": AppEnvironment.TEST,
        "llm_provider": "openai",
        "llm_model": "test-model",
        "llm_api_key": "test-key",
        "llm_base_url": "https://llm.example.test/v1",
        "llm_timeout_seconds": 5.0,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def make_request(*, evidence_ids: tuple[str, ...] = ("evidence-1",)) -> LlmRequest:
    return LlmRequest(
        model="test-model",
        system_prompt="system",
        user_prompt="user password=supersecret",
        prompt_version="classification.v1",
        max_output_tokens=100,
        response_schema={"type": "object"},
        evidence_ids=evidence_ids,
    )


async def test_mock_provider_is_deterministic_and_safe() -> None:
    provider = DeterministicMockProvider()
    request = make_request(evidence_ids=("a", "b"))

    first = await provider.complete(request)
    second = await provider.complete(request)

    assert first.text == second.text
    assert "supersecret" not in first.text
    payload = json.loads(first.text)
    assert payload["category"] == "unknown"
    assert payload["requires_human_investigation"] is True
    assert [item["evidence_id"] for item in payload["evidence"]] == ["a", "b"]


async def test_openai_adapter_sends_key_and_parses_usage() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured["path"] = request.url.path
        captured["authorization"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return httpx2.Response(
            200,
            json={
                "model": "test-model",
                "choices": [{"message": {"content": '{"ok":true}'}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7},
            },
        )

    client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler),
        base_url="https://llm.example.test/v1",
    )
    provider = OpenAIProvider(settings=make_settings(), client=client)

    response = await provider.complete(make_request())

    assert captured["path"] == "/v1/chat/completions"
    assert captured["authorization"] == "Bearer test-key"
    assert captured["body"]["model"] == "test-model"
    assert captured["body"]["response_format"] == {"type": "json_object"}
    assert response.text == '{"ok":true}'
    assert response.model == "test-model"
    assert response.prompt_tokens == 11
    assert response.completion_tokens == 7
    await provider.aclose()


@pytest.mark.parametrize("status_code", [408, 429, 500, 503])
async def test_openai_adapter_maps_transient_status_codes(status_code: int) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(status_code, json={})

    provider = OpenAIProvider(
        settings=make_settings(),
        client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler),
            base_url="https://llm.example.test/v1",
        ),
    )

    with pytest.raises(LlmTransientError):
        await provider.complete(make_request())
    await provider.aclose()


@pytest.mark.parametrize("status_code", [400, 401, 403, 404])
async def test_openai_adapter_maps_permanent_status_codes(status_code: int) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(status_code, json={})

    provider = OpenAIProvider(
        settings=make_settings(),
        client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler),
            base_url="https://llm.example.test/v1",
        ),
    )

    with pytest.raises(LlmPermanentError):
        await provider.complete(make_request())
    await provider.aclose()


async def test_openai_adapter_maps_transport_errors() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        del request
        raise httpx2.ConnectError("network down")

    provider = OpenAIProvider(
        settings=make_settings(),
        client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler),
            base_url="https://llm.example.test/v1",
        ),
    )

    with pytest.raises(LlmTransientError):
        await provider.complete(make_request())
    await provider.aclose()


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"choices": []},
        {"choices": [{"message": {"content": None}}]},
    ],
)
async def test_openai_adapter_rejects_malformed_envelopes(body: dict[str, Any]) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        del request
        return httpx2.Response(200, json=body)

    provider = OpenAIProvider(
        settings=make_settings(),
        client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(handler),
            base_url="https://llm.example.test/v1",
        ),
    )

    with pytest.raises(LlmPermanentError):
        await provider.complete(make_request())
    await provider.aclose()


async def test_openai_adapter_requires_an_api_key() -> None:
    provider = OpenAIProvider(
        settings=Settings(
            _env_file=None,
            app_env=AppEnvironment.TEST,
            llm_provider="mock",
            llm_api_key=SecretStr(""),
        ),
        client=httpx2.AsyncClient(base_url="https://llm.example.test/v1"),
    )

    with pytest.raises(LlmPermanentError):
        await provider.complete(make_request())
    await provider.aclose()
