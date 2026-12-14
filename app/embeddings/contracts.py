"""Provider-independent embedding contracts and vector validation."""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from numbers import Real
from typing import Protocol, runtime_checkable


class EmbeddingProviderError(RuntimeError):
    """A safe embedding failure with a stable code and retry classification."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class EmbeddingIdentity:
    provider: str
    model: str
    dimension: int
    normalization: str = "l2"
    preprocessing_version: int = 1
    endpoint: str | None = None
    device: str | None = None


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Generate bounded, normalized document and query embedding batches."""

    @property
    def identity(self) -> EmbeddingIdentity: ...

    @property
    def max_batch_size(self) -> int: ...

    def check_available(self) -> bool: ...

    async def embed_documents(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]: ...

    async def embed_query(self, text: str) -> tuple[float, ...]: ...


def validate_embedding(
    vector: Sequence[object],
    *,
    dimension: int,
) -> tuple[float, ...]:
    """Reject malformed vectors and return an L2-normalized finite tuple."""
    if type(dimension) is not int or dimension < 1:
        raise EmbeddingProviderError("invalid_dimension", "Embedding dimension is invalid.")
    if (
        not isinstance(vector, Sequence)
        or isinstance(vector, (str, bytes))
        or len(vector) != dimension
    ):
        raise EmbeddingProviderError(
            "embedding_dimension_mismatch",
            "Embedding output does not match the configured dimension.",
        )
    values: list[float] = []
    for value in vector:
        if isinstance(value, bool) or not isinstance(value, Real):
            raise EmbeddingProviderError(
                "invalid_embedding",
                "Embedding output must contain only finite numbers.",
            )
        number = float(value)
        if not math.isfinite(number):
            raise EmbeddingProviderError(
                "invalid_embedding",
                "Embedding output must contain only finite numbers.",
            )
        values.append(number)
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm == 0:
        raise EmbeddingProviderError(
            "invalid_embedding",
            "Embedding output must have a finite, non-zero norm.",
        )
    return tuple(value / norm for value in values)


def validate_embedding_texts(
    texts: Sequence[str],
    *,
    max_batch_size: int,
) -> tuple[str, ...]:
    """Validate a non-empty bounded batch without logging its contents."""
    if not isinstance(texts, Sequence) or isinstance(texts, (str, bytes)):
        raise EmbeddingProviderError(
            "invalid_embedding_input",
            "Embedding input must be a batch.",
        )
    if not 1 <= len(texts) <= max_batch_size:
        raise EmbeddingProviderError(
            "embedding_batch_limit",
            "Embedding batch is empty or exceeds the configured limit.",
        )
    if any(not isinstance(text, str) or not text.strip() for text in texts):
        raise EmbeddingProviderError(
            "invalid_embedding_input",
            "Embedding input must contain non-empty text.",
        )
    return tuple(texts)
