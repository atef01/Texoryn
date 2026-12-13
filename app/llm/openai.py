"""OpenAI Chat Completions transport using strict JSON Schema output."""

import json
from typing import Any

import httpx

from app.llm.provider import (
    LLMProvider,
    ProviderCompletion,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
    provider_response_schema,
)

_ENDPOINT = "https://api.openai.com/v1/chat/completions"
_MAX_RESPONSE_BYTES = 256 * 1024


class OpenAIChatProvider(LLMProvider):
    """One explicitly configured OpenAI-compatible Chat Completions provider."""

    def __init__(self, client: httpx.AsyncClient, *, api_key: str, model: str) -> None:
        self._client = client
        self._api_key = api_key
        self._model = model

    async def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
    ) -> ProviderCompletion:
        payload = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "max_completion_tokens": max_output_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "texoryn_grounded_answer",
                    "strict": True,
                    "schema": provider_response_schema(),
                },
            },
        }
        try:
            async with self._client.stream(
                "POST",
                _ENDPOINT,
                json=payload,
                headers={"Authorization": f"Bearer {self._api_key}"},
            ) as response:
                if response.status_code == 429:
                    raise ProviderRateLimited
                if response.status_code >= 400:
                    raise ProviderUnavailable
                body = await _read_bounded_response(response)
        except httpx.TimeoutException:
            raise ProviderTimeout from None
        except httpx.RequestError:
            raise ProviderUnavailable from None

        try:
            decoded = json.loads(body)
            content = _completion_content(decoded)
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            raise ProviderUnavailable from None
        return ProviderCompletion(content=content, provider="openai", model=self._model)


async def _read_bounded_response(response: httpx.Response) -> bytes:
    body = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=8192):
        body.extend(chunk)
        if len(body) > _MAX_RESPONSE_BYTES:
            raise ProviderUnavailable
    return bytes(body)


def _completion_content(payload: Any) -> str:
    if not isinstance(payload, dict):
        raise ValueError("provider response must be an object")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ValueError("provider response has no completion choice")
    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise ValueError("provider response has no message")
    content = message.get("content")
    if not isinstance(content, str) or not content:
        raise ValueError("provider response has no content")
    return content
