"""Provider-independent vector generation and metadata contract tests."""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.embeddings.contracts import EmbeddingIdentity
from app.vectorstores.common import (
    compare_generation_pages,
    generation_table_name,
    pgvector_index_strategy,
    qdrant_collection_name,
    validate_page_vectors,
)
from app.vectorstores.contracts import (
    EmbeddingGeneration,
    PageVector,
    VectorStoreError,
)


def _generation(*, dimension: int = 1024, provider: str = "pgvector", strategy: str = ""):
    if not strategy:
        strategy = pgvector_index_strategy(dimension) if provider == "pgvector" else "qdrant_hnsw"
    return EmbeddingGeneration(
        id=uuid4().hex,
        identity=EmbeddingIdentity("sentence-transformers", "BAAI/bge-m3", dimension),
        vector_store=provider,
        state="indexing",
        index_strategy=strategy,
        created_at=datetime.now(UTC).isoformat(),
    )


@pytest.mark.parametrize(
    ("dimension", "strategy"),
    [
        (1, "hnsw_vector"),
        (1024, "hnsw_vector"),
        (2000, "hnsw_vector"),
        (2001, "hnsw_halfvec"),
        (4000, "hnsw_halfvec"),
    ],
)
def test_pgvector_dimension_strategy_is_explicit(dimension: int, strategy: str) -> None:
    assert pgvector_index_strategy(dimension) == strategy


@pytest.mark.parametrize("dimension", [0, -1, 4001])
def test_pgvector_rejects_unsupported_dimensions(dimension: int) -> None:
    with pytest.raises(VectorStoreError):
        pgvector_index_strategy(dimension)


def test_generation_names_derive_only_from_validated_uuid() -> None:
    generation = _generation()

    assert generation_table_name(generation) == f"texoryn_vectors_{generation.id}"
    assert generation_table_name(_generation(provider="qdrant", dimension=1024)).startswith(
        "texoryn_vectors_"
    )
    assert qdrant_collection_name(_generation(provider="qdrant", dimension=1024)).startswith(
        "texoryn_"
    )
    with pytest.raises(VectorStoreError):
        generation_table_name(
            EmbeddingGeneration(
                id='"; DROP TABLE documents; --',
                identity=generation.identity,
                vector_store="pgvector",
                state="indexing",
                index_strategy="hnsw_vector",
                created_at="",
            )
        )


def test_page_vector_metadata_and_dimension_are_validated() -> None:
    generation = _generation(dimension=2)
    item = PageVector(
        document_id="a" * 32,
        page_id="b" * 32,
        page_number=1,
        content_fingerprint="c" * 64,
        vector=(3.0, 4.0),
    )

    result = validate_page_vectors(generation, (item,))
    assert result[0].vector == (0.6, 0.8)
    with pytest.raises(VectorStoreError, match="dimension"):
        validate_page_vectors(generation, (replace(item, vector=(1.0,)),))


def test_generation_page_verification_detects_missing_stale_and_extra() -> None:
    result = compare_generation_pages(
        (("a" * 32, "1" * 64), ("b" * 32, "2" * 64)),
        (("a" * 32, "1" * 64), ("b" * 32, "3" * 64), ("c" * 32, "4" * 64)),
    )

    assert not result.complete
    assert result.expected_page_count == 2
    assert result.verified_page_count == 1
    assert result.stale_page_ids == ("b" * 32, "c" * 32)


def test_generation_page_verification_rejects_duplicate_manifests() -> None:
    with pytest.raises(VectorStoreError, match="duplicates"):
        compare_generation_pages((("a" * 32, "1" * 64),) * 2, ())


class _FakeModels:
    class Distance:
        COSINE = "Cosine"

    class VectorParams:
        def __init__(self, *, size, distance):
            self.size = size
            self.distance = distance

    class HnswConfigDiff:
        def __init__(self, **kwargs):
            self.options = kwargs

    class PointStruct:
        def __init__(self, *, id, vector, payload):
            self.id = id
            self.vector = vector
            self.payload = payload

    class PointIdsList:
        def __init__(self, *, points):
            self.points = points

    class MatchValue:
        def __init__(self, *, value):
            self.value = value

    class FieldCondition:
        def __init__(self, *, key, match):
            self.key = key
            self.match = match

    class Filter:
        def __init__(self, *, must):
            self.must = must

    class FilterSelector:
        def __init__(self, *, filter):
            self.filter = filter


class _FakeQdrant:
    def __init__(self) -> None:
        self.collections: dict[str, object] = {}
        self.points: dict[str, dict[str, object]] = {}
        self.created = 0

    def collection_exists(self, name):
        return name in self.collections

    def create_collection(self, *, collection_name, vectors_config, hnsw_config):
        self.created += 1
        self.collections[collection_name] = SimpleNamespace(
            config=SimpleNamespace(params=SimpleNamespace(vectors=vectors_config))
        )
        self.points[collection_name] = {}

    def get_collection(self, name):
        return self.collections[name]

    def get_collections(self):
        return SimpleNamespace(collections=tuple(self.collections))

    def upsert(self, *, collection_name, points, wait):
        assert wait
        self.points[collection_name].update({point.id: point for point in points})
        return SimpleNamespace(status="completed")

    def query_points(self, *, collection_name, query, query_filter, limit, with_payload):
        points = list(self.points[collection_name].values())
        if query_filter is not None:
            doc_id = query_filter.must[0].match.value
            points = [point for point in points if point.payload["document_id"] == doc_id]
        points.sort(
            key=lambda point: sum(
                left * right for left, right in zip(point.vector, query, strict=True)
            ),
            reverse=True,
        )
        return SimpleNamespace(
            points=tuple(
                SimpleNamespace(
                    payload=point.payload,
                    score=sum(
                        left * right for left, right in zip(point.vector, query, strict=True)
                    ),
                )
                for point in points[:limit]
            )
        )

    def scroll(
        self,
        *,
        collection_name,
        limit,
        offset,
        with_payload,
        with_vectors,
    ):
        del with_payload, with_vectors
        all_points = list(self.points[collection_name].values())
        start = 0 if offset is None else offset
        selected = all_points[start : start + limit]
        next_offset = start + len(selected) if start + len(selected) < len(all_points) else None
        points = [SimpleNamespace(payload=point.payload) for point in selected]
        return points, next_offset

    def delete(self, *, collection_name, points_selector, wait):
        del wait
        if isinstance(points_selector, _FakeModels.PointIdsList):
            for point_id in points_selector.points:
                self.points[collection_name].pop(point_id, None)
            return
        document_id = points_selector.filter.must[0].match.value
        self.points[collection_name] = {
            point_id: point
            for point_id, point in self.points[collection_name].items()
            if point.payload["document_id"] != document_id
        }

    def delete_collection(self, name):
        self.collections.pop(name, None)
        self.points.pop(name, None)


def test_qdrant_provision_upsert_filter_verify_and_delete(tmp_path) -> None:
    from app.core.config import Settings
    from app.vectorstores.qdrant import QdrantVectorStore

    settings = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_path=tmp_path / "db.sqlite3",
        document_storage_dir=tmp_path / "documents",
    )
    client = _FakeQdrant()
    store = QdrantVectorStore(settings, client=client, models=_FakeModels)
    generation = _generation(provider="qdrant", dimension=2)
    store.ensure_generation(generation)
    store.ensure_generation(generation)

    page_id = "b" * 32
    document_id = "a" * 32
    fingerprint = "c" * 64
    store.upsert(
        generation,
        (
            PageVector(
                document_id=document_id,
                page_id=page_id,
                page_number=1,
                content_fingerprint=fingerprint,
                vector=(1.0, 0.0),
            ),
        ),
    )
    results = store.search(generation, (1.0, 0.0), limit=5, document_id=document_id)
    verified = store.verify_generation(generation, ((page_id, fingerprint),))

    assert client.created == 1
    assert len(results) == 1
    assert results[0].page_id == page_id
    assert results[0].similarity == 1.0
    assert verified.complete
    store.delete_document(generation, document_id)
    assert store.verify_generation(generation, ((page_id, fingerprint),)).missing_page_ids


def test_qdrant_rejects_existing_dimension_mismatch_and_protects_active(tmp_path) -> None:
    from app.core.config import Settings
    from app.vectorstores.qdrant import QdrantVectorStore

    settings = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_path=tmp_path / "db.sqlite3",
        document_storage_dir=tmp_path / "documents",
    )
    client = _FakeQdrant()
    store = QdrantVectorStore(settings, client=client, models=_FakeModels)
    generation = _generation(provider="qdrant", dimension=2)
    store.ensure_generation(generation)
    client.collections[qdrant_collection_name(generation)] = SimpleNamespace(
        config=SimpleNamespace(
            params=SimpleNamespace(vectors=_FakeModels.VectorParams(size=3, distance="Cosine"))
        )
    )

    with pytest.raises(VectorStoreError, match="incompatible"):
        store.ensure_generation(generation)
    with pytest.raises(VectorStoreError, match="active"):
        store.delete_generation(
            EmbeddingGeneration(
                id=generation.id,
                identity=generation.identity,
                vector_store="qdrant",
                state="active",
                index_strategy=generation.index_strategy,
                created_at=generation.created_at,
            )
        )
