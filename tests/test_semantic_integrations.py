"""Real pgvector and Qdrant adapter tests; services are isolated by environment URL."""

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, make_url

from app.core.config import Settings
from app.embeddings.contracts import EmbeddingIdentity
from app.infrastructure.database import create_session_factory
from app.parsers.models import ExtractedPage
from app.storage.documents import DocumentService, DocumentStatus
from app.vectorstores.contracts import EmbeddingGeneration, PageVector, VectorStoreError
from app.vectorstores.pgvector import PgVectorStore
from app.vectorstores.qdrant import QdrantVectorStore

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_POSTGRES_URL = os.environ.get("TEXORYN_A12_TEST_DATABASE_URL")
_QDRANT_URL = os.environ.get("TEXORYN_A12_QDRANT_URL")


@pytest.fixture
def pgvector_runtime(tmp_path: Path) -> Iterator[tuple[object, DocumentService]]:
    if not _POSTGRES_URL:
        pytest.skip("set TEXORYN_A12_TEST_DATABASE_URL to an isolated pgvector PostgreSQL service")
    base_url = make_url(_POSTGRES_URL)
    if base_url.get_backend_name() != "postgresql":
        pytest.fail("TEXORYN_A12_TEST_DATABASE_URL must use PostgreSQL")
    base_url = base_url.set(drivername="postgresql+psycopg")
    admin_engine = create_engine(base_url, connect_args={"connect_timeout": 5})
    schema = f"texoryn_a12_{uuid4().hex}"
    scoped_url = base_url.set(query={**base_url.query, "options": f"-csearch_path={schema}"})
    engine = None
    with admin_engine.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    try:
        config = Config(str(PROJECT_ROOT / "alembic.ini"))
        config.attributes["database_url"] = scoped_url
        command.upgrade(config, "head")
        engine = create_engine(scoped_url, connect_args={"connect_timeout": 5})
        yield engine, DocumentService(create_session_factory(engine))
    finally:
        if engine is not None:
            engine.dispose()
        with admin_engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin_engine.dispose()


def _completed_page(documents: DocumentService, text: str) -> tuple[str, str]:
    document = documents.create_document(
        original_filename="vector.pdf",
        content_type="application/pdf",
        file_size=20,
        sha256=uuid4().hex + uuid4().hex,
    )
    documents.transition_status(document.id, DocumentStatus.PROCESSING)
    documents.save_extracted_pages(
        document.id,
        (
            ExtractedPage(
                source_filename="vector.pdf",
                source_path="/private/vector.pdf",
                page=1,
                page_count=1,
                language="en",
                extractor="text_layer",
                ocr=False,
                ocr_confidence=None,
                text=text,
                text_norm=text,
            ),
        ),
    )
    return document.id, documents.get_pages(document.id)[0].id


def _generation(
    provider: str,
    *,
    dimension: int = 3,
    endpoint: str | None = None,
    state: str = "indexing",
) -> EmbeddingGeneration:
    return EmbeddingGeneration(
        id=uuid4().hex,
        identity=EmbeddingIdentity("sentence-transformers", "integration-model", dimension),
        vector_store=provider,
        state=state,
        index_strategy="hnsw_vector" if provider == "pgvector" else "qdrant_hnsw",
        created_at=datetime.now(UTC).isoformat(),
        vector_store_endpoint=endpoint,
    )


def test_real_pgvector_isolation_filtering_reindex_and_delete(pgvector_runtime) -> None:
    engine, documents = pgvector_runtime
    document_id, page_id = _completed_page(documents, "English French العربية")
    store = PgVectorStore(engine)
    first = _generation("pgvector")
    expected = ((page_id, "a" * 64),)
    first_vector = PageVector(
        document_id=document_id,
        page_id=page_id,
        page_number=1,
        content_fingerprint="a" * 64,
        vector=(1.0, 0.0, 0.0),
    )
    store.ensure_generation(first)
    store.upsert(first, (first_vector,))

    assert store.check_available()
    assert store.verify_generation(first, expected).complete
    assert store.verify_pages(first, expected).complete
    result = store.search(first, (1.0, 0.0, 0.0), limit=5, document_id=document_id)
    assert result[0].page_id == page_id
    with pytest.raises(VectorStoreError, match="dimension"):
        store.ensure_generation(
            EmbeddingGeneration(
                id=first.id,
                identity=EmbeddingIdentity("sentence-transformers", "integration-model", 4),
                vector_store="pgvector",
                state="indexing",
                index_strategy="hnsw_vector",
                created_at=first.created_at,
            )
        )

    second = _generation("pgvector")
    store.ensure_generation(second)
    assert store.verify_generation(second, expected).missing_page_ids == (page_id,)
    assert store.search(first, (1.0, 0.0, 0.0), limit=5)
    store.upsert(second, (first_vector,))
    assert store.verify_generation(second, expected).complete
    store.delete_document(second, document_id)
    assert store.verify_generation(second, expected).missing_page_ids == (page_id,)
    store.delete_generation(first)
    store.delete_generation(second)


def test_real_qdrant_upsert_filter_verify_dimension_and_delete(tmp_path: Path) -> None:
    if not _QDRANT_URL:
        pytest.skip("set TEXORYN_A12_QDRANT_URL to an isolated Qdrant service")
    settings = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_path=tmp_path / "db.sqlite3",
        document_storage_dir=tmp_path / "documents",
        qdrant_url=_QDRANT_URL,
    )
    store = QdrantVectorStore(settings)
    generation = _generation("qdrant", endpoint=_QDRANT_URL)
    document_a = uuid4().hex
    document_b = uuid4().hex
    page_a = uuid4().hex
    page_b = uuid4().hex
    expected = ((page_a, "a" * 64), (page_b, "b" * 64))
    try:
        store.ensure_generation(generation)
        store.upsert(
            generation,
            (
                PageVector(document_a, page_a, 1, "a" * 64, (1.0, 0.0, 0.0)),
                PageVector(document_b, page_b, 2, "b" * 64, (0.0, 1.0, 0.0)),
            ),
        )
        assert store.check_available()
        assert store.verify_generation(generation, expected).complete
        assert store.verify_pages(generation, (expected[0],)).complete
        assert len(store.search(generation, (1.0, 0.0, 0.0), limit=5, document_id=document_a)) == 1
        with pytest.raises(VectorStoreError, match="incompatible"):
            store.ensure_generation(
                EmbeddingGeneration(
                    id=generation.id,
                    identity=EmbeddingIdentity(
                        "sentence-transformers",
                        "integration-model",
                        4,
                    ),
                    vector_store="qdrant",
                    state="indexing",
                    index_strategy="qdrant_hnsw",
                    created_at=generation.created_at,
                    vector_store_endpoint=_QDRANT_URL,
                )
            )
        store.delete_pages(generation, (page_a,))
        assert store.verify_generation(generation, expected).missing_page_ids == (page_a,)
        store.delete_document(generation, document_b)
        store.delete_generation(generation)
    finally:
        store.delete_generation(generation)


def test_real_qdrant_reports_unavailable_service_without_fallback(tmp_path: Path) -> None:
    settings = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_path=tmp_path / "db.sqlite3",
        document_storage_dir=tmp_path / "documents",
        qdrant_url="http://127.0.0.1:1",
        qdrant_timeout_seconds=0.2,
    )
    store = QdrantVectorStore(settings)
    generation = _generation("qdrant", endpoint=settings.qdrant_url)

    assert not store.check_available()
    with pytest.raises(VectorStoreError, match="provisioning"):
        store.ensure_generation(generation)
