"""OpenAI-compatible chat-completions provider.

Only one approved provider adapter is implemented. Credentials come from the
runtime secret manager (never source or committed environment files), prompts and
responses are never logged, and provider errors expose status codes only.
"""

from __future__ import annotations

from typing import Any

import httpx2

from test_resolution.config.settings import Settings
from test_resolution.domain.errors import LlmPermanentError, LlmTransientError
from test_resolution.ports.llm import LlmRequest, LlmResponse

_TRANSIENT_STATUS_CODES = frozenset({408, 409, 425, 429})


class OpenAIProvider:
    """Minimal OpenAI-compatible ``/chat/completions`` client."""

    def __init__(
        self,
        *,
        settings: Settings,
        client: httpx2.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._client = client or httpx2.AsyncClient(
            base_url=settings.llm_base_url,
            timeout=settings.llm_timeout_seconds,
            follow_redirects=False,
        )

    async def complete(self, request: LlmRequest) -> LlmResponse:
        api_key = self._settings.llm_api_key.get_secret_value()
        if not api_key:
            msg = "the OpenAI provider is not configured with an API key"
            raise LlmPermanentError(msg)

        payload: dict[str, Any] = {
            "model": request.model,
            "messages": [
                {"role": "system", "content": request.system_prompt},
                {"role": "user", "content": request.user_prompt},
            ],
            "temperature": request.temperature,
            "max_tokens": request.max_output_tokens,
            "response_format": {"type": "json_object"},
        }

        try:
            response = await self._client.post(
                "/chat/completions",
                json=payload,
                headers={"Authorization": f"Bearer {api_key}"},
            )
        except httpx2.TimeoutException as exc:
            msg = "the model provider timed out"
            raise LlmTransientError(msg) from exc
        except httpx2.TransportError as exc:
            msg = "the model provider could not be reached"
            raise LlmTransientError(msg) from exc

        if response.status_code in _TRANSIENT_STATUS_CODES or response.status_code >= 500:
            msg = f"the model provider returned a transient status ({response.status_code})"
            raise LlmTransientError(msg)
        if response.status_code >= 400:
            msg = f"the model provider rejected the request ({response.status_code})"
            raise LlmPermanentError(msg)

        try:
            body: Any = response.json()
        except ValueError as exc:
            msg = "the model provider returned an unreadable response envelope"
            raise LlmPermanentError(msg) from exc

        if not isinstance(body, dict):
            msg = "the model provider returned an unexpected response envelope"
            raise LlmPermanentError(msg)

        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            msg = "the model provider returned no completion"
            raise LlmPermanentError(msg)

        message = choices[0].get("message")
        if not isinstance(message, dict):
            msg = "the model provider returned no message"
            raise LlmPermanentError(msg)

        content = message.get("content")
        if not isinstance(content, str):
            msg = "the model provider returned non-text content"
            raise LlmPermanentError(msg)

        usage = body.get("usage")
        prompt_tokens = self._token_count(usage, "prompt_tokens")
        completion_tokens = self._token_count(usage, "completion_tokens")
        model = body.get("model")
        return LlmResponse(
            text=content,
            model=model if isinstance(model, str) and model else request.model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _token_count(usage: Any, key: str) -> int:
        if not isinstance(usage, dict):
            return 0
        value = usage.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return 0
        return value
