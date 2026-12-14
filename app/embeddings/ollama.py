"""Ollama embeddings HTTP adapter; service startup remains the operator's responsibility."""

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

_MAX_RESPONSE_BYTES = 64 * 1024 * 1024


class OllamaEmbeddingProvider(EmbeddingProvider):
    """Use Ollama's batch `/api/embed` endpoint with bounded requests."""

    def __init__(self, client: httpx.AsyncClient, settings: Settings) -> None:
        if settings.embedding_model is None or settings.embedding_dimension is None:
            raise ValueError("embedding model and dimension must be configured")
        self._client = client
        self._base_url = settings.ollama_url.rstrip("/")
        self._model = settings.embedding_model
        self._dimension = settings.embedding_dimension
        self._batch_size = settings.embedding_batch_size
        self._timeout = settings.embedding_timeout_seconds

    @property
    def identity(self) -> EmbeddingIdentity:
        return EmbeddingIdentity(
            "ollama",
            self._model,
            self._dimension,
            endpoint=self._base_url,
        )

    @property
    def max_batch_size(self) -> int:
        return self._batch_size

    def check_available(self) -> bool:
        try:
            with httpx.Client(timeout=min(self._timeout, 1.0), follow_redirects=False) as client:
                response = client.get(f"{self._base_url}/api/version")
            return response.status_code == 200
        except httpx.HTTPError:
            return False

    async def embed_documents(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        values = validate_embedding_texts(texts, max_batch_size=self._batch_size)
        try:
            async with self._client.stream(
                "POST",
                f"{self._base_url}/api/embed",
                json={"model": self._model, "input": list(values)},
                timeout=self._timeout,
                follow_redirects=False,
            ) as response:
                if response.status_code >= 400:
                    retryable = response.status_code == 429 or response.status_code >= 500
                    raise EmbeddingProviderError(
                        "embedding_provider_error",
                        "The Ollama embeddings provider rejected the request.",
                        retryable=retryable,
                    )
                body = await _read_bounded(response)
        except EmbeddingProviderError:
            raise
        except httpx.TimeoutException:
            raise EmbeddingProviderError(
                "embedding_timeout",
                "The Ollama embeddings provider timed out.",
                retryable=True,
            ) from None
        except httpx.RequestError:
            raise EmbeddingProviderError(
                "embedding_provider_unavailable",
                "The Ollama embeddings provider is unavailable.",
                retryable=True,
            ) from None
        try:
            payload = json.loads(body)
            rows = _ollama_rows(payload, len(values))
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            raise EmbeddingProviderError(
                "invalid_embedding_response",
                "The Ollama embeddings provider returned an invalid response.",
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
                "The Ollama embeddings response exceeded its size limit.",
            )
    return bytes(body)


def _ollama_rows(payload: Any, expected_count: int) -> tuple[Sequence[object], ...]:
    if not isinstance(payload, dict):
        raise ValueError("response is not an object")
    rows = payload.get("embeddings")
    if (
        not isinstance(rows, list)
        or len(rows) != expected_count
        or any(not isinstance(row, list) for row in rows)
    ):
        raise ValueError("response item count does not match request")
    return tuple(rows)
