"""Embedding vector validation and contract tests."""

import math

import pytest

from app.embeddings.contracts import (
    EmbeddingIdentity,
    EmbeddingProviderError,
    validate_embedding,
)


def test_embedding_validation_returns_normalized_finite_vector() -> None:
    assert validate_embedding((3, 4), dimension=2) == (0.6, 0.8)


@pytest.mark.parametrize(
    ("vector", "dimension", "code"),
    [
        ((1.0,), 2, "embedding_dimension_mismatch"),
        ((1.0, math.nan), 2, "invalid_embedding"),
        ((1.0, math.inf), 2, "invalid_embedding"),
        ((0.0, 0.0), 2, "invalid_embedding"),
        ((True, 1.0), 2, "invalid_embedding"),
    ],
)
def test_embedding_validation_rejects_malformed_vectors(
    vector: tuple[object, ...],
    dimension: int,
    code: str,
) -> None:
    with pytest.raises(EmbeddingProviderError) as raised:
        validate_embedding(vector, dimension=dimension)
    assert raised.value.code == code


def test_embedding_identity_is_provider_independent_metadata() -> None:
    identity = EmbeddingIdentity(
        provider="sentence-transformers",
        model="BAAI/bge-m3",
        dimension=1024,
    )

    assert identity.dimension == 1024
    assert identity.normalization == "l2"
    assert identity.preprocessing_version == 1
