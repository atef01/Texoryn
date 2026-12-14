"""Semantic retrieval tests for stable evidence mapping and document restrictions."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_search_provider
from app.core.config import Settings
from app.embeddings.contracts import EmbeddingIdentity
from app.embeddings.indexing import page_content_fingerprint
from app.infrastructure.database import create_database_engine, create_session_factory
from app.llm.provider import ProviderCompletion
from app.main import create_app
from app.parsers.models import ExtractedPage
from app.retrieval.service import AnswerService
from app.search.contracts import (
    PaginationRequest,
    RankingMetadata,
    SearchFilters,
    SearchPage,
    SearchQueryError,
    SearchRequest,
    SearchResult,
)
from app.search.semantic import SemanticSearchService
from app.storage.documents import DocumentService, DocumentStatus
from app.storage.models import EmbeddingGenerationRow, SemanticIndexState
from app.vectorstores.contracts import VectorMatch

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class _Embedding:
    identity = EmbeddingIdentity(
        "sentence-transformers",
        "test-model",
        2,
        device="cpu",
    )

    async def embed_query(self, text: str) -> tuple[float, ...]:
        assert text == "full natural-language question"
        return (1.0, 0.0)


class _VectorStore:
    def __init__(self) -> None:
        self.matches: tuple[VectorMatch, ...] = ()

    def search(self, generation, vector, *, limit, document_id=None):
        del generation, vector
        matching = tuple(
            item for item in self.matches if document_id is None or item.document_id == document_id
        )
        return matching[:limit]


class _Providers:
    def __init__(self, store: _VectorStore) -> None:
        self.store = store
        self.embedding_provider = _Embedding()

    def embedding(self, identity):
        assert identity == self.embedding_provider.identity
        return self.embedding_provider

    def vector_store(self, generation):
        del generation
        return self.store


@pytest.fixture
def database(tmp_path: Path):
    database_path = tmp_path / "semantic-search.sqlite3"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_path"] = database_path
    command.upgrade(config, "head")
    engine = create_database_engine(database_path)
    yield engine, create_session_factory(engine)
    engine.dispose()


def _create_document(service: DocumentService, name: str, text: str) -> str:
    document = service.create_document(
        original_filename=name,
        content_type="application/pdf",
        file_size=20,
        sha256=uuid4().hex + uuid4().hex,
    )
    service.transition_status(document.id, DocumentStatus.PROCESSING)
    service.save_extracted_pages(
        document.id,
        (
            ExtractedPage(
                source_filename=name,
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


def test_semantic_results_map_current_evidence_and_respect_document_filter(
    database,
    tmp_path: Path,
) -> None:
    _engine, sessions = database
    documents = DocumentService(sessions)
    selected_id = _create_document(documents, "selected.pdf", "selected evidence")
    other_id = _create_document(documents, "other.pdf", "other evidence")
    page = documents.get_pages(selected_id)[0]
    stale_page = documents.get_pages(other_id)[0]
    generation_id = uuid4().hex
    now = datetime.now(UTC)
    with sessions.begin() as session:
        session.add(
            EmbeddingGenerationRow(
                id=generation_id,
                profile_fingerprint="a" * 64,
                embedding_provider="sentence-transformers",
                embedding_model="test-model",
                embedding_dimension=2,
                embedding_device="cpu",
                normalization="l2",
                preprocessing_version=1,
                vector_store_provider="qdrant",
                vector_store_endpoint="http://127.0.0.1:6333",
                index_strategy="qdrant_hnsw",
                state="active",
                expected_page_count=2,
                indexed_page_count=2,
                created_at=now,
                updated_at=now,
            )
        )
        session.flush()
        state = session.get(SemanticIndexState, 1)
        assert state is not None
        state.active_generation_id = generation_id

    store = _VectorStore()
    store.matches = (
        VectorMatch(
            document_id=selected_id,
            page_id=page.id,
            page_number=1,
            content_fingerprint=page_content_fingerprint(page.text_norm, 1),
            similarity=0.95,
        ),
        VectorMatch(
            document_id=selected_id,
            page_id=page.id,
            page_number=1,
            content_fingerprint="f" * 64,
            similarity=0.9,
        ),
        VectorMatch(
            document_id=other_id,
            page_id=stale_page.id,
            page_number=1,
            content_fingerprint=page_content_fingerprint(stale_page.text_norm, 1),
            similarity=0.85,
        ),
    )
    service = SemanticSearchService(
        Settings(
            environment="test",
            data_dir=tmp_path / "data",
            database_path=tmp_path / "semantic-search.sqlite3",
            document_storage_dir=tmp_path / "documents",
            semantic_enabled=True,
            embedding_model="test-model",
            embedding_dimension=2,
            vector_store_provider="qdrant",
        ),
        sessions,
        _Providers(store),
    )
    request = SearchRequest(
        query="full natural-language question",
        filters=SearchFilters(document_id=selected_id),
        pagination=PaginationRequest(page_size=5),
        page_text_max_chars=100,
        mode="semantic",
    )

    result = asyncio.run(service.retrieve(request))

    assert result.total == 1
    assert result.results[0].document_id == selected_id
    assert result.results[0].snippet == "selected evidence"
    assert result.results[0].ranking is not None
    assert result.results[0].ranking.method == "cosine_similarity"


def test_semantic_retrieval_rejects_offset_pages(database, tmp_path: Path) -> None:
    _engine, sessions = database
    service = SemanticSearchService(
        Settings(
            environment="test",
            data_dir=tmp_path / "data",
            database_path=tmp_path / "semantic-search.sqlite3",
            document_storage_dir=tmp_path / "documents",
            semantic_enabled=True,
            embedding_model="test-model",
            embedding_dimension=2,
            vector_store_provider="qdrant",
        ),
        sessions,
        _Providers(_VectorStore()),
    )
    request = SearchRequest(
        query="full natural-language question",
        pagination=PaginationRequest(page=2, page_size=5),
        mode="semantic",
    )

    with pytest.raises(SearchQueryError, match="page must be 1"):
        asyncio.run(service.retrieve(request))


def test_search_api_exposes_semantic_mode_without_changing_lexical_default(
    tmp_path: Path,
) -> None:
    settings = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_path=tmp_path / "api.sqlite3",
        document_storage_dir=tmp_path / "documents",
    )
    app = create_app(settings)
    calls: list[str] = []
    now = datetime.now(UTC)

    class _Search:
        def retrieve(self, request):
            calls.append(request.mode)
            return _search_page(now)

        async def retrieve_semantic(self, request):
            calls.append(request.mode)
            return _search_page(now)

    app.dependency_overrides[get_search_provider] = lambda: _Search()

    async def request_modes():
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            lexical = await client.get("/api/v1/search", params={"q": "amber"})
            semantic = await client.get(
                "/api/v1/search",
                params={"q": "amber", "mode": "semantic"},
            )
        return lexical, semantic

    lexical, semantic = asyncio.run(request_modes())
    assert lexical.status_code == semantic.status_code == 200
    assert calls == ["lexical", "semantic"]
    assert lexical.json()["data"]["results"][0]["relevance_score"] == 0.9


def _search_page(created_at: datetime) -> SearchPage:
    return SearchPage(
        query="amber",
        total=1,
        page=1,
        page_size=20,
        results=(
            SearchResult(
                document_id="a" * 32,
                original_filename="source.pdf",
                page_number=1,
                page_text="Amber appears in the source evidence.",
                snippet="Amber appears",
                score=0.9,
                language="en",
                extractor="text_layer",
                document_created_at=created_at,
                ranking=RankingMetadata("cosine_similarity", True),
            ),
        ),
    )


def test_rag_can_opt_into_semantic_evidence_and_preserves_citations() -> None:
    document_id = "a" * 32

    class _Documents:
        def get_document(self, document_id: str):
            raise AssertionError(f"unexpected document lookup: {document_id}")

    class _Search:
        def retrieve(self, request):
            raise AssertionError(f"unexpected lexical retrieval: {request}")

        async def retrieve_semantic(self, request):
            assert request.mode == "semantic"
            assert request.query == "What color is the evidence?"
            return SearchPage(
                query=request.query,
                total=1,
                page=1,
                page_size=request.pagination.page_size,
                results=(
                    SearchResult(
                        document_id=document_id,
                        original_filename="evidence.pdf",
                        page_number=3,
                        page_text="The documented color is amber.",
                        snippet="The documented color is amber.",
                        score=0.93,
                        language="en",
                        extractor="text_layer",
                        document_created_at=datetime.now(UTC),
                        ranking=RankingMetadata("cosine_similarity", True),
                    ),
                ),
            )

    class _Provider:
        async def generate(self, **kwargs):
            del kwargs
            return ProviderCompletion(
                '{"claims":[{"text":"The color is amber.","sources":["S1"]}],'
                '"insufficient_evidence":false}',
                "test",
                "test-model",
            )

    service = AnswerService(
        _Search(),  # type: ignore[arg-type]
        _Documents(),  # type: ignore[arg-type]
        _Provider(),
        max_retrieval_pages=5,
        max_context_chars=12000,
        max_page_chars=6000,
        max_output_tokens=256,
    )
    result = asyncio.run(
        service.answer(
            "What color is the evidence?",
            retrieval_mode="semantic",
        )
    )
    assert result.answer == "The color is amber."
    assert result.citations[0].document_id == document_id
    assert result.citations[0].page_number == 3
