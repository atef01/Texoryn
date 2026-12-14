"""Durable semantic indexing tests independent of model and vector services."""

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.embeddings.contracts import EmbeddingIdentity, EmbeddingProviderError
from app.embeddings.indexing import enqueue_document_indexing
from app.embeddings.worker import EmbeddingIndexWorker
from app.infrastructure.database import create_database_engine, create_session_factory
from app.parsers.models import ExtractedPage
from app.storage.documents import DocumentService, DocumentStatus
from app.storage.models import (
    Document,
    EmbeddingCleanupOutbox,
    EmbeddingGenerationRow,
    EmbeddingIndexJob,
    SemanticIndexState,
)
from app.vectorstores.contracts import GenerationVerification, PageVector

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def database(tmp_path: Path):
    database_path = tmp_path / "semantic.sqlite3"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_path"] = database_path
    command.upgrade(config, "head")
    engine = create_database_engine(database_path)
    sessions = create_session_factory(engine)
    yield engine, sessions
    engine.dispose()


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_path=tmp_path / "semantic.sqlite3",
        document_storage_dir=tmp_path / "documents",
        semantic_enabled=True,
        embedding_model="test-model",
        embedding_dimension=2,
        vector_store_provider="qdrant",
        **overrides,
    )


def _complete_document(service: DocumentService, text: str) -> str:
    document = service.create_document(
        original_filename="semantic.pdf",
        content_type="application/pdf",
        file_size=20,
        sha256="a" * 64,
    )
    service.transition_status(document.id, DocumentStatus.PROCESSING)
    service.save_extracted_pages(
        document.id,
        (
            ExtractedPage(
                source_filename="semantic.pdf",
                source_path="/private/semantic.pdf",
                page=1,
                page_count=1,
                language="en",
                extractor="text_layer",
                ocr=False,
                ocr_confidence=None,
                text=text,
                text_norm=text.strip(),
            ),
        ),
    )
    return document.id


def _add_staging_generation(sessions: sessionmaker[Session], document_id: str) -> str:
    generation_id = uuid4().hex
    now = datetime.now(UTC)
    with sessions.begin() as session:
        generation = EmbeddingGenerationRow(
            id=generation_id,
            profile_fingerprint="b" * 64,
            embedding_provider="sentence-transformers",
            embedding_model="test-model",
            embedding_dimension=2,
            embedding_device="cpu",
            normalization="l2",
            preprocessing_version=1,
            vector_store_provider="qdrant",
            vector_store_endpoint="http://127.0.0.1:6333",
            index_strategy="qdrant_hnsw",
            state="indexing",
            expected_page_count=1,
            indexed_page_count=0,
            created_at=now,
            updated_at=now,
        )
        session.add(generation)
        session.flush()
        state = session.get(SemanticIndexState, 1)
        assert state is not None
        state.staging_generation_id = generation_id
        enqueue_document_indexing(
            session,
            document_id,
            page_epoch=state.page_epoch,
        )
    return generation_id


class _FakeEmbedding:
    identity = EmbeddingIdentity(
        "sentence-transformers",
        "test-model",
        2,
        device="cpu",
    )
    max_batch_size = 8

    def __init__(self, *, failure: bool = False) -> None:
        self.failure = failure

    def check_available(self) -> bool:
        return True

    async def embed_documents(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        if self.failure:
            raise EmbeddingProviderError(
                "test_embedding_failure",
                "controlled failure",
            )
        return tuple((1.0, 0.0) for _text in texts)

    async def embed_query(self, text: str) -> tuple[float, ...]:
        return (1.0, 0.0)


class _FakeStore:
    def __init__(self) -> None:
        self.vectors: dict[str, PageVector] = {}
        self.deleted_documents: list[str] = []

    def ensure_generation(self, generation) -> None:
        del generation

    def upsert(self, generation, vectors: Sequence[PageVector]) -> None:
        del generation
        self.vectors.update({vector.page_id: vector for vector in vectors})

    def delete_pages(self, generation, page_ids: Sequence[str]) -> None:
        del generation
        for page_id in page_ids:
            self.vectors.pop(page_id, None)

    def delete_document(self, generation, document_id: str) -> None:
        del generation
        self.deleted_documents.append(document_id)
        self.vectors = {
            page_id: vector
            for page_id, vector in self.vectors.items()
            if vector.document_id != document_id
        }

    def verify_pages(self, generation, expected) -> GenerationVerification:
        del generation
        expected = tuple(expected)
        actual = tuple(
            (page_id, self.vectors[page_id].content_fingerprint)
            for page_id, _fingerprint in expected
            if page_id in self.vectors
        )
        from app.vectorstores.common import compare_generation_pages

        return compare_generation_pages(expected, actual)


class _FakeProviders:
    def __init__(self, embedding: _FakeEmbedding, store: _FakeStore) -> None:
        self.embedding_provider = embedding
        self.store = store

    def embedding(self, identity):
        assert identity == self.embedding_provider.identity
        return self.embedding_provider

    def vector_store(self, generation):
        del generation
        return self.store


def test_index_worker_persists_vectors_and_keeps_parser_completion_independent(
    database,
    tmp_path: Path,
) -> None:
    _engine, sessions = database
    documents = DocumentService(sessions)
    document_id = _complete_document(documents, "semantic page content")
    generation_id = _add_staging_generation(sessions, document_id)
    embedding = _FakeEmbedding()
    store = _FakeStore()
    worker = EmbeddingIndexWorker(
        _settings(tmp_path),
        sessions,
        _FakeProviders(embedding, store),
    )

    assert asyncio.run(worker.run_once()) is True
    with sessions() as session:
        job = session.scalar(
            select(EmbeddingIndexJob).where(
                EmbeddingIndexJob.generation_id == generation_id,
                EmbeddingIndexJob.document_id == document_id,
            )
        )
        document = session.get(Document, document_id)
        generation = session.get(EmbeddingGenerationRow, generation_id)

    assert job is not None and job.status == "completed"
    assert job.indexed_page_count == 1
    assert document is not None and document.status == "completed"
    assert generation is not None and generation.indexed_page_count == 1
    assert len(store.vectors) == 1


def test_embedding_failure_marks_index_job_without_rolling_back_pages(database, tmp_path: Path):
    _engine, sessions = database
    documents = DocumentService(sessions)
    document_id = _complete_document(documents, "page remains searchable lexically")
    generation_id = _add_staging_generation(sessions, document_id)
    worker = EmbeddingIndexWorker(
        _settings(tmp_path, embedding_max_retries=1),
        sessions,
        _FakeProviders(_FakeEmbedding(failure=True), _FakeStore()),
    )

    assert asyncio.run(worker.run_once()) is True
    with sessions() as session:
        job = session.scalar(
            select(EmbeddingIndexJob).where(
                EmbeddingIndexJob.generation_id == generation_id,
                EmbeddingIndexJob.document_id == document_id,
            )
        )
    assert job is not None and job.status == "failed"
    assert job.error_code == "test_embedding_failure"
    assert documents.get_document(document_id).status == "completed"
    assert documents.get_pages(document_id)[0].text == "page remains searchable lexically"


def test_document_deletion_uses_durable_qdrant_cleanup_outbox(database, tmp_path: Path) -> None:
    _engine, sessions = database
    documents = DocumentService(sessions)
    document_id = _complete_document(documents, "remove from the vector store")
    generation_id = _add_staging_generation(sessions, document_id)
    documents.delete_document(document_id)
    embedding = _FakeEmbedding()
    store = _FakeStore()
    worker = EmbeddingIndexWorker(
        _settings(tmp_path),
        sessions,
        _FakeProviders(embedding, store),
    )

    assert asyncio.run(worker.run_once()) is True
    with sessions() as session:
        outbox = session.scalar(
            select(EmbeddingCleanupOutbox).where(
                EmbeddingCleanupOutbox.generation_id == generation_id,
                EmbeddingCleanupOutbox.document_id == document_id,
            )
        )

    assert outbox is not None and outbox.status == "completed"
    assert store.deleted_documents == [document_id]
