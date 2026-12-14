"""OpenAI embeddings API adapter using the existing HTTPX runtime dependency."""

import json
from collections.abc import Sequence
from typing import Any

import httpx

from app.core.config import Settings
from app.embeddings.contracts import (
    EmbeddingIdentity,
    EmbeddingProvider,
    EmbeddingProviderError,
    validate_embedding,
    validate_embedding_texts,
)

_ENDPOINT = "https://api.openai.com/v1/embeddings"
_MAX_RESPONSE_BYTES = 64 * 1024 * 1024


class OpenAIEmbeddingProvider(EmbeddingProvider):
    """Bounded embeddings requests; API credentials and input are never logged."""

    def __init__(self, client: httpx.AsyncClient, settings: Settings) -> None:
        if settings.embedding_model is None or settings.embedding_dimension is None:
            raise ValueError("embedding model and dimension must be configured")
        self._client = client
        self._api_key = (
            settings.embedding_openai_api_key.get_secret_value()
            if settings.embedding_openai_api_key is not None
            else None
        )
        self._model = settings.embedding_model
        self._dimension = settings.embedding_dimension
        self._batch_size = settings.embedding_batch_size
        self._timeout = settings.embedding_timeout_seconds

    @property
    def identity(self) -> EmbeddingIdentity:
        return EmbeddingIdentity("openai", self._model, self._dimension)

    @property
    def max_batch_size(self) -> int:
        return self._batch_size

    def check_available(self) -> bool:
        return self._api_key is not None and bool(self._api_key.strip())

    async def embed_documents(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        values = validate_embedding_texts(texts, max_batch_size=self._batch_size)
        if not self.check_available():
            raise EmbeddingProviderError(
                "embedding_credentials_missing",
                "The OpenAI embeddings provider has no environment credential.",
            )
        payload: dict[str, object] = {
            "model": self._model,
            "input": list(values),
            "encoding_format": "float",
        }
        if self._model.startswith("text-embedding-3"):
            payload["dimensions"] = self._dimension
        try:
            async with self._client.stream(
                "POST",
                _ENDPOINT,
                json=payload,
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=self._timeout,
                follow_redirects=False,
            ) as response:
                if response.status_code >= 400:
                    retryable = response.status_code == 429 or response.status_code >= 500
                    raise EmbeddingProviderError(
                        "embedding_provider_error",
                        "The OpenAI embeddings provider rejected the request.",
                        retryable=retryable,
                    )
                body = await _read_bounded(response)
        except EmbeddingProviderError:
            raise
        except httpx.TimeoutException:
            raise EmbeddingProviderError(
                "embedding_timeout",
                "The OpenAI embeddings provider timed out.",
                retryable=True,
            ) from None
        except httpx.RequestError:
            raise EmbeddingProviderError(
                "embedding_provider_unavailable",
                "The OpenAI embeddings provider is unavailable.",
                retryable=True,
            ) from None
        try:
            response_data = json.loads(body)
            rows = _openai_rows(response_data, len(values))
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            raise EmbeddingProviderError(
                "invalid_embedding_response",
                "The OpenAI embeddings provider returned an invalid response.",
            ) from None
        return tuple(validate_embedding(row, dimension=self._dimension) for row in rows)

    async def embed_query(self, text: str) -> tuple[float, ...]:
        return (await self.embed_documents((text,)))[0]


async def _read_bounded(response: httpx.Response) -> bytes:
    body = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=8192):
        body.extend(chunk)
        if len(body) > _MAX_RESPONSE_BYTES:
            raise EmbeddingProviderError(
                "embedding_response_too_large",
                "The OpenAI embeddings response exceeded its size limit.",
            )
    return bytes(body)


def _openai_rows(payload: Any, expected_count: int) -> tuple[Sequence[object], ...]:
    if not isinstance(payload, dict):
        raise ValueError("response is not an object")
    data = payload.get("data")
    if not isinstance(data, list) or len(data) != expected_count:
        raise ValueError("response item count does not match request")
    indexed: dict[int, Sequence[object]] = {}
    for row in data:
        if not isinstance(row, dict):
            raise ValueError("response item is malformed")
        index = row.get("index")
        vector = row.get("embedding")
        if (
            type(index) is not int
            or not 0 <= index < expected_count
            or index in indexed
            or not isinstance(vector, list)
        ):
            raise ValueError("response item is malformed")
        indexed[index] = vector
    if set(indexed) != set(range(expected_count)):
        raise ValueError("response indices are incomplete")
    return tuple(indexed[index] for index in range(expected_count))
