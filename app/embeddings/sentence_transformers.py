"""Lazy local sentence-transformers embedding provider."""

import asyncio
import importlib.util
import threading
from collections.abc import Sequence
from typing import Any

from app.core.config import Settings
from app.embeddings.contracts import (
    EmbeddingIdentity,
    EmbeddingProvider,
    EmbeddingProviderError,
    validate_embedding,
    validate_embedding_texts,
)


class SentenceTransformersProvider(EmbeddingProvider):
    """Load a local model only when a semantic request or indexing job needs it."""

    def __init__(self, settings: Settings) -> None:
        if settings.embedding_model is None or settings.embedding_dimension is None:
            raise ValueError("embedding model and dimension must be configured")
        self._model_name = settings.embedding_model
        self._dimension = settings.embedding_dimension
        self._device = settings.embedding_device
        self._timeout = settings.embedding_timeout_seconds
        self._batch_size = settings.embedding_batch_size
        self._model: Any | None = None
        self._load_lock = threading.Lock()

    @property
    def identity(self) -> EmbeddingIdentity:
        return EmbeddingIdentity(
            provider="sentence-transformers",
            model=self._model_name,
            dimension=self._dimension,
            device=self._device,
        )

    @property
    def max_batch_size(self) -> int:
        return self._batch_size

    def check_available(self) -> bool:
        if self._model is not None:
            return True
        if importlib.util.find_spec("sentence_transformers") is None:
            return False
        try:
            from huggingface_hub import snapshot_download

            snapshot_download(self._model_name, local_files_only=True)
        except Exception:
            return False
        return True

    async def embed_documents(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        return await self._embed(texts, kind="document")

    async def embed_query(self, text: str) -> tuple[float, ...]:
        return (await self._embed((text,), kind="query"))[0]

    async def _embed(
        self,
        texts: Sequence[str],
        *,
        kind: str,
    ) -> tuple[tuple[float, ...], ...]:
        values = validate_embedding_texts(texts, max_batch_size=self._batch_size)
        try:
            raw = await asyncio.wait_for(
                asyncio.to_thread(self._encode, values, kind),
                timeout=self._timeout,
            )
        except TimeoutError:
            raise EmbeddingProviderError(
                "embedding_timeout",
                "The local embedding model exceeded its time limit.",
                retryable=True,
            ) from None
        except EmbeddingProviderError:
            raise
        except Exception:
            raise EmbeddingProviderError(
                "embedding_failed",
                "The local embedding model failed.",
                retryable=True,
            ) from None
        return _validated_rows(raw, len(values), self._dimension)

    def _encode(self, texts: tuple[str, ...], kind: str) -> object:
        model = self._get_model()
        method = getattr(model, "encode_document" if kind == "document" else "encode_query", None)
        if not callable(method):
            method = model.encode
        return method(
            list(texts),
            batch_size=min(len(texts), self._batch_size),
            convert_to_numpy=True,
            normalize_embeddings=False,
            show_progress_bar=False,
        )

    def _get_model(self) -> Any:
        if self._model is not None:
            return self._model
        with self._load_lock:
            if self._model is not None:
                return self._model
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError:
                raise EmbeddingProviderError(
                    "embedding_runtime_missing",
                    "Install the sentence-transformers optional dependency.",
                ) from None
            try:
                self._model = SentenceTransformer(self._model_name, device=self._device)
            except Exception:
                raise EmbeddingProviderError(
                    "embedding_model_unavailable",
                    "The configured local embedding model could not be loaded.",
                    retryable=True,
                ) from None
        return self._model


def _validated_rows(
    raw: object,
    expected_count: int,
    dimension: int,
) -> tuple[tuple[float, ...], ...]:
    tolist = getattr(raw, "tolist", None)
    rows = tolist() if callable(tolist) else raw
    if not isinstance(rows, (list, tuple)):
        raise EmbeddingProviderError("invalid_embedding", "Embedding output is malformed.")
    if (
        expected_count == 1
        and len(rows) == dimension
        and all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in rows)
    ):
        rows = [rows]
    if len(rows) != expected_count:
        raise EmbeddingProviderError("invalid_embedding", "Embedding batch output is incomplete.")
    if any(not isinstance(row, (list, tuple)) for row in rows):
        raise EmbeddingProviderError("invalid_embedding", "Embedding output is malformed.")
    return tuple(validate_embedding(row, dimension=dimension) for row in rows)
