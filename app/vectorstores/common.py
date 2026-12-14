"""Shared validation and naming rules for generation-aware vector stores."""

import re
from collections.abc import Iterable
from uuid import UUID

from app.embeddings.contracts import EmbeddingProviderError, validate_embedding
from app.vectorstores.contracts import (
    EmbeddingGeneration,
    GenerationVerification,
    PageVector,
    VectorStoreError,
)

_GENERATION_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_DOCUMENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")


def generation_id(value: str) -> str:
    if not isinstance(value, str) or not _GENERATION_ID_RE.fullmatch(value):
        raise VectorStoreError("invalid_generation_id", "Vector generation identifier is invalid.")
    return value


def generation_table_name(generation: EmbeddingGeneration) -> str:
    return f"texoryn_vectors_{generation_id(generation.id)}"


def qdrant_collection_name(generation: EmbeddingGeneration) -> str:
    return f"texoryn_{generation_id(generation.id)}"


def pgvector_index_strategy(dimension: int) -> str:
    if type(dimension) is not int or dimension < 1:
        raise VectorStoreError("invalid_dimension", "Vector dimension is invalid.")
    if dimension <= 2000:
        return "hnsw_vector"
    if dimension <= 4000:
        return "hnsw_halfvec"
    raise VectorStoreError(
        "dimension_not_supported",
        "pgvector HNSW supports up to 4000 dimensions; select Qdrant for larger vectors.",
    )


def validate_generation(generation: EmbeddingGeneration, provider: str) -> str:
    generation_id(generation.id)
    if generation.vector_store != provider:
        raise VectorStoreError(
            "generation_provider_mismatch",
            "Vector generation is configured for a different storage provider.",
        )
    if generation.identity.dimension < 1:
        raise VectorStoreError("invalid_dimension", "Vector dimension is invalid.")
    return generation.id


def validate_page_vectors(
    generation: EmbeddingGeneration,
    vectors: Iterable[PageVector],
) -> tuple[PageVector, ...]:
    result = tuple(vectors)
    if not result:
        return ()
    seen: set[str] = set()
    validated: list[PageVector] = []
    for item in result:
        if not isinstance(item, PageVector):
            raise VectorStoreError("invalid_vector_record", "Vector record is invalid.")
        if (
            not isinstance(item.document_id, str)
            or not _DOCUMENT_ID_RE.fullmatch(item.document_id)
            or not isinstance(item.page_id, str)
            or not _DOCUMENT_ID_RE.fullmatch(item.page_id)
            or item.page_id in seen
            or type(item.page_number) is not int
            or item.page_number < 1
            or not isinstance(item.content_fingerprint, str)
            or not _FINGERPRINT_RE.fullmatch(item.content_fingerprint)
        ):
            raise VectorStoreError("invalid_vector_record", "Vector record metadata is invalid.")
        try:
            vector = validate_embedding(
                item.vector,
                dimension=generation.identity.dimension,
            )
        except EmbeddingProviderError as exc:
            raise VectorStoreError(exc.code, str(exc)) from None
        seen.add(item.page_id)
        validated.append(
            PageVector(
                document_id=item.document_id,
                page_id=item.page_id,
                page_number=item.page_number,
                content_fingerprint=item.content_fingerprint,
                vector=vector,
            )
        )
    return tuple(validated)


def compare_generation_pages(
    expected: Iterable[tuple[str, str]],
    actual: Iterable[tuple[str, str]],
) -> GenerationVerification:
    expected_items = tuple(expected)
    actual_items = tuple(actual)
    expected_map = dict(expected_items)
    actual_map = dict(actual_items)
    if len(expected_map) != len(expected_items) or len(actual_map) != len(actual_items):
        raise VectorStoreError("invalid_page_manifest", "Expected page manifest has duplicates.")
    missing = tuple(sorted(set(expected_map) - set(actual_map)))
    stale = tuple(
        sorted(
            page_id
            for page_id in set(expected_map) & set(actual_map)
            if expected_map[page_id] != actual_map[page_id]
        )
    )
    extra = tuple(sorted(set(actual_map) - set(expected_map)))
    verified = len(expected_map) - len(missing) - len(stale)
    return GenerationVerification(
        expected_page_count=len(expected_map),
        verified_page_count=verified,
        missing_page_ids=missing[:100],
        stale_page_ids=(*stale[:100], *extra[: max(0, 100 - len(stale))]),
    )


def qdrant_page_uuid(page_id: str) -> str:
    if not isinstance(page_id, str) or not _DOCUMENT_ID_RE.fullmatch(page_id):
        raise VectorStoreError("invalid_page_id", "Page identifier is invalid.")
    return str(UUID(hex=page_id))
