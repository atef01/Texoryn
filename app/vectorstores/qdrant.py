"""Qdrant vector storage with one validated collection per generation."""

from collections.abc import Iterable, Sequence
from typing import Any

from app.core.config import Settings
from app.embeddings.contracts import validate_embedding
from app.vectorstores.common import (
    compare_generation_pages,
    qdrant_collection_name,
    qdrant_page_uuid,
    validate_generation,
    validate_page_vectors,
)
from app.vectorstores.contracts import (
    EmbeddingGeneration,
    GenerationVerification,
    PageVector,
    VectorMatch,
    VectorStore,
    VectorStoreCapabilities,
    VectorStoreError,
)


class QdrantVectorStore(VectorStore):
    """Provision idempotent Qdrant collections; never auto-start or substitute services."""

    def __init__(
        self,
        settings: Settings,
        client: Any | None = None,
        models: Any | None = None,
    ) -> None:
        self._timeout = settings.qdrant_timeout_seconds
        if client is None:
            try:
                from qdrant_client import QdrantClient
                from qdrant_client import models as qdrant_models
            except ImportError:
                raise VectorStoreError(
                    "qdrant_runtime_missing",
                    "Install the vector-qdrant optional dependency to use Qdrant.",
                ) from None
            try:
                client = QdrantClient(
                    url=settings.qdrant_url,
                    api_key=(
                        settings.qdrant_api_key.get_secret_value()
                        if settings.qdrant_api_key is not None
                        else None
                    ),
                    timeout=self._timeout,
                    prefer_grpc=False,
                )
            except Exception:
                raise VectorStoreError(
                    "qdrant_client_invalid",
                    "Qdrant client configuration is invalid.",
                ) from None
            if models is None:
                models = qdrant_models
        elif models is None:
            try:
                from qdrant_client import models
            except ImportError:
                raise VectorStoreError(
                    "qdrant_runtime_missing",
                    "Install the vector-qdrant optional dependency to use Qdrant.",
                ) from None
        self._client = client
        self._models = models

    @property
    def capabilities(self) -> VectorStoreCapabilities:
        return VectorStoreCapabilities(
            provider="qdrant",
            index_strategy="qdrant_hnsw",
            minimum_dimension=1,
            maximum_dimension=None,
            supports_document_filter=True,
        )

    def check_available(self) -> bool:
        try:
            self._client.get_collections()
            return True
        except Exception:
            return False

    def ensure_generation(self, generation: EmbeddingGeneration) -> None:
        validate_generation(generation, "qdrant")
        name = qdrant_collection_name(generation)
        expected_size = generation.identity.dimension
        try:
            if not self._client.collection_exists(name):
                self._client.create_collection(
                    collection_name=name,
                    vectors_config=self._models.VectorParams(
                        size=expected_size,
                        distance=self._models.Distance.COSINE,
                    ),
                    hnsw_config=self._models.HnswConfigDiff(m=16, ef_construct=100),
                )
            info = self._client.get_collection(name)
        except Exception:
            raise VectorStoreError(
                "generation_provision_failed",
                "Qdrant generation provisioning failed; retry after resolving the service error.",
                retryable=True,
            ) from None
        self._validate_collection(info, expected_size)

    def upsert(
        self,
        generation: EmbeddingGeneration,
        vectors: Sequence[PageVector],
    ) -> None:
        validate_generation(generation, "qdrant")
        records = validate_page_vectors(generation, vectors)
        if not records:
            return
        points = [
            self._models.PointStruct(
                id=qdrant_page_uuid(item.page_id),
                vector=list(item.vector),
                payload={
                    "generation_id": generation.id,
                    "document_id": item.document_id,
                    "page_id": item.page_id,
                    "page_number": item.page_number,
                    "content_fingerprint": item.content_fingerprint,
                },
            )
            for item in records
        ]
        try:
            result = self._client.upsert(
                collection_name=qdrant_collection_name(generation),
                points=points,
                wait=True,
            )
            status = getattr(result, "status", None)
            if status is not None and str(status).lower().split(".")[-1] not in {
                "completed",
                "acknowledged",
            }:
                raise VectorStoreError(
                    "vector_upsert_unconfirmed",
                    "Qdrant did not confirm the embedding batch.",
                    retryable=True,
                )
        except VectorStoreError:
            raise
        except Exception:
            raise VectorStoreError(
                "vector_upsert_failed",
                "Qdrant could not store the embedding batch.",
                retryable=True,
            ) from None

    def search(
        self,
        generation: EmbeddingGeneration,
        vector: Sequence[float],
        *,
        limit: int,
        document_id: str | None = None,
    ) -> tuple[VectorMatch, ...]:
        validate_generation(generation, "qdrant")
        query = validate_embedding(vector, dimension=generation.identity.dimension)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise VectorStoreError("invalid_limit", "Vector retrieval limit must be from 1 to 100.")
        filters = None
        if document_id is not None:
            if not _is_uuid_hex(document_id):
                raise VectorStoreError("invalid_document_id", "Document identifier is invalid.")
            filters = self._models.Filter(
                must=[
                    self._models.FieldCondition(
                        key="document_id",
                        match=self._models.MatchValue(value=document_id),
                    )
                ]
            )
        try:
            response = self._client.query_points(
                collection_name=qdrant_collection_name(generation),
                query=list(query),
                query_filter=filters,
                limit=limit,
                with_payload=True,
            )
            return tuple(_vector_match(point) for point in response.points)
        except VectorStoreError:
            raise
        except Exception:
            raise VectorStoreError(
                "vector_search_failed",
                "Qdrant retrieval failed.",
                retryable=True,
            ) from None

    def verify_generation(
        self,
        generation: EmbeddingGeneration,
        expected: Iterable[tuple[str, str]],
    ) -> GenerationVerification:
        validate_generation(generation, "qdrant")
        expected_items = tuple(expected)
        actual: list[tuple[str, str]] = []
        offset: Any | None = None
        try:
            if not self._client.collection_exists(qdrant_collection_name(generation)):
                return compare_generation_pages(expected_items, ())
            while True:
                points, next_offset = self._client.scroll(
                    collection_name=qdrant_collection_name(generation),
                    limit=256,
                    offset=offset,
                    with_payload=["page_id", "content_fingerprint"],
                    with_vectors=False,
                )
                for point in points:
                    payload = point.payload or {}
                    page_id = payload.get("page_id")
                    fingerprint = payload.get("content_fingerprint")
                    if not isinstance(page_id, str) or not isinstance(fingerprint, str):
                        raise VectorStoreError(
                            "generation_verification_failed",
                            "Qdrant generation contains invalid page metadata.",
                        )
                    actual.append((page_id, fingerprint))
                if next_offset is None:
                    break
                if next_offset == offset:
                    raise VectorStoreError(
                        "generation_verification_failed",
                        "Qdrant pagination did not advance.",
                    )
                offset = next_offset
        except VectorStoreError:
            raise
        except Exception:
            raise VectorStoreError(
                "generation_verification_failed",
                "Qdrant generation verification failed.",
                retryable=True,
            ) from None
        return compare_generation_pages(expected_items, actual)

    def verify_pages(
        self,
        generation: EmbeddingGeneration,
        expected: Iterable[tuple[str, str]],
    ) -> GenerationVerification:
        validate_generation(generation, "qdrant")
        expected_items = tuple(expected)
        if not expected_items:
            return compare_generation_pages((), ())
        try:
            points = self._client.retrieve(
                collection_name=qdrant_collection_name(generation),
                ids=[qdrant_page_uuid(page_id) for page_id, _ in expected_items],
                with_payload=["page_id", "content_fingerprint"],
                with_vectors=False,
            )
            actual: list[tuple[str, str]] = []
            for point in points:
                payload = point.payload or {}
                page_id = payload.get("page_id")
                fingerprint = payload.get("content_fingerprint")
                if not isinstance(page_id, str) or not isinstance(fingerprint, str):
                    raise VectorStoreError(
                        "generation_verification_failed",
                        "Qdrant generation contains invalid page metadata.",
                    )
                actual.append((page_id, fingerprint))
        except VectorStoreError:
            raise
        except Exception:
            raise VectorStoreError(
                "generation_verification_failed",
                "Qdrant page verification failed.",
                retryable=True,
            ) from None
        return compare_generation_pages(expected_items, actual)

    def delete_pages(self, generation: EmbeddingGeneration, page_ids: Sequence[str]) -> None:
        validate_generation(generation, "qdrant")
        if not page_ids:
            return
        try:
            collection_name = qdrant_collection_name(generation)
            if not self._client.collection_exists(collection_name):
                return
            points = [qdrant_page_uuid(page_id) for page_id in page_ids]
            self._client.delete(
                collection_name=collection_name,
                points_selector=self._models.PointIdsList(points=points),
                wait=True,
            )
        except Exception:
            raise VectorStoreError(
                "vector_delete_failed",
                "Qdrant could not delete the requested pages.",
                retryable=True,
            ) from None

    def delete_document(self, generation: EmbeddingGeneration, document_id: str) -> None:
        validate_generation(generation, "qdrant")
        if not _is_uuid_hex(document_id):
            raise VectorStoreError("invalid_document_id", "Document identifier is invalid.")
        selector = self._models.FilterSelector(
            filter=self._models.Filter(
                must=[
                    self._models.FieldCondition(
                        key="document_id",
                        match=self._models.MatchValue(value=document_id),
                    )
                ]
            )
        )
        try:
            collection_name = qdrant_collection_name(generation)
            if not self._client.collection_exists(collection_name):
                return
            self._client.delete(
                collection_name=collection_name,
                points_selector=selector,
                wait=True,
            )
        except Exception:
            raise VectorStoreError(
                "vector_delete_failed",
                "Qdrant could not delete the requested document.",
                retryable=True,
            ) from None

    def delete_generation(self, generation: EmbeddingGeneration) -> None:
        validate_generation(generation, "qdrant")
        if generation.state == "active":
            raise VectorStoreError(
                "active_generation_protected",
                "The active vector generation cannot be deleted.",
            )
        name = qdrant_collection_name(generation)
        try:
            if self._client.collection_exists(name):
                self._client.delete_collection(name)
        except Exception:
            raise VectorStoreError(
                "generation_delete_failed",
                "Qdrant generation cleanup failed; retry after resolving the service error.",
                retryable=True,
            ) from None

    @staticmethod
    def _validate_collection(info: Any, expected_size: int) -> None:
        try:
            vectors = info.config.params.vectors
            if isinstance(vectors, dict):
                if len(vectors) != 1:
                    raise ValueError
                vectors = next(iter(vectors.values()))
            size = vectors.size
            distance = str(vectors.distance).lower().split(".")[-1]
        except (AttributeError, TypeError, ValueError):
            raise VectorStoreError(
                "generation_schema_mismatch",
                "Existing Qdrant collection has an unsupported vector configuration.",
            ) from None
        if size != expected_size or distance != "cosine":
            raise VectorStoreError(
                "generation_schema_mismatch",
                "Existing Qdrant collection has an incompatible dimension or distance metric.",
            )


def _vector_match(point: Any) -> VectorMatch:
    payload = point.payload
    if not isinstance(payload, dict):
        raise VectorStoreError("invalid_vector_result", "Qdrant result metadata is invalid.")
    document_id = payload.get("document_id")
    page_id = payload.get("page_id")
    page_number = payload.get("page_number")
    fingerprint = payload.get("content_fingerprint")
    similarity = point.score
    if (
        not isinstance(document_id, str)
        or not _is_uuid_hex(document_id)
        or not isinstance(page_id, str)
        or not _is_uuid_hex(page_id)
        or type(page_number) is not int
        or page_number < 1
        or not isinstance(fingerprint, str)
        or len(fingerprint) != 64
        or not isinstance(similarity, (int, float))
    ):
        raise VectorStoreError("invalid_vector_result", "Qdrant result metadata is invalid.")
    return VectorMatch(
        document_id=document_id,
        page_id=page_id,
        page_number=page_number,
        content_fingerprint=fingerprint,
        similarity=float(similarity),
    )


def _is_uuid_hex(value: str) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 32
        and all(char in "0123456789abcdef" for char in value)
    )
