"""Provider contract, application-service, and composition-root tests."""

import asyncio
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine

from app.composition import (
    WorkerDatabaseUnavailable,
    create_api_runtime,
    create_worker_runtime,
)
from app.core.config import Settings
from app.infrastructure.database import (
    SQLiteDatabase,
)
from app.ingestion.contracts import (
    ClaimedJob,
    ProcessingJobProvider,
)
from app.ingestion.queue import ProcessingQueue
from app.ingestion.worker import DocumentWorker
from app.llm.openai import OpenAIChatProvider
from app.llm.provider import LLMProvider, ProviderCompletion
from app.main import create_app
from app.parsers.contracts import ParserProvider
from app.parsers.models import ExtractedPage, ParserExecutionMetadata, ParserResult
from app.parsers.rust import RustParserAdapter
from app.persistence.contracts import (
    DatabaseProvider,
    DocumentRepository,
    DocumentStatus,
)
from app.retrieval.service import AnswerService
from app.search.contracts import (
    SearchAdapter,
    SearchPage,
    SearchProvider,
    SearchRequest,
    SearchResult,
)
from app.search.orchestrator import SearchOrchestrator
from app.search.service import SearchService
from app.services.documents import DocumentWorkflow
from app.storage.contracts import DocumentStorage, StoredFile
from app.storage.documents import DocumentService
from app.storage.files import LocalFileStorage

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_path=tmp_path / "db.sqlite3",
        document_storage_dir=tmp_path / "documents",
        **overrides,
    )


def _migrate(path: Path) -> None:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_path"] = path
    command.upgrade(config, "head")


def _page(text: str = "injected evidence") -> ExtractedPage:
    return ExtractedPage(
        source_filename="evidence.pdf",
        source_path="/private/evidence.pdf",
        page=1,
        page_count=1,
        language="en",
        extractor="text_layer",
        ocr=False,
        ocr_confidence=None,
        text=text,
        text_norm=text,
    )


def test_current_adapters_satisfy_provider_contracts(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _migrate(settings.database_path)
    database = SQLiteDatabase(settings)
    client = httpx.AsyncClient()
    try:
        assert isinstance(database, DatabaseProvider)
        assert isinstance(DocumentService(database.sessions), DocumentRepository)
        assert isinstance(LocalFileStorage(settings.document_storage_dir), DocumentStorage)
        assert isinstance(RustParserAdapter(settings), ParserProvider)
        assert isinstance(SearchService(database.sessions), SearchAdapter)
        assert isinstance(SearchOrchestrator(SearchService(database.sessions)), SearchProvider)
        assert isinstance(ProcessingQueue(database.sessions), ProcessingJobProvider)
        assert isinstance(OpenAIChatProvider(client, api_key="test-key", model="test"), LLMProvider)
    finally:
        asyncio.run(client.aclose())
        database.close()


class _MemoryDocuments:
    def __init__(self) -> None:
        self.created: dict[str, object] | None = None

    def create_document(self, **values: object) -> SimpleNamespace:
        self.created = values
        return SimpleNamespace(
            id="doc-id",
            storage_key=values["storage_key"],
            original_filename=values["original_filename"],
            content_type=values["content_type"],
            file_size=values["file_size"],
            sha256=values["sha256"],
            status=DocumentStatus.UPLOADED,
        )


class _MemoryStorage:
    def __init__(self) -> None:
        self.removed: list[str] = []

    def store_pdf(
        self,
        source: BytesIO,
        *,
        filename: str | None,
        content_type: str | None,
        max_size_bytes: int,
    ) -> StoredFile:
        return StoredFile("a" * 32, len(source.read()), "b" * 64)

    def resolve_for_read(self, storage_key: str) -> Path:
        return Path("/private") / storage_key

    def remove(self, storage_key: str) -> None:
        self.removed.append(storage_key)

    def begin_delete(self, storage_key: str):
        raise NotImplementedError

    def restore_delete(self, pending: object) -> None:
        raise NotImplementedError

    def finish_delete(self, pending: object) -> None:
        raise NotImplementedError


def test_document_workflow_uses_repository_and_storage_contracts() -> None:
    documents = _MemoryDocuments()
    files = _MemoryStorage()
    workflow = DocumentWorkflow(documents, files)

    result = workflow.upload(
        BytesIO(b"pdf"),
        filename="input.pdf",
        content_type="application/pdf",
        max_size_bytes=100,
    )

    assert result.id == "doc-id"
    assert documents.created is not None
    assert documents.created["storage_key"] == "a" * 32
    assert files.removed == []


class _FakeSearch:
    def __init__(self) -> None:
        self.called = False

    def retrieve(self, request: SearchRequest) -> SearchPage:
        self.called = True
        match = SearchResult(
            document_id="d" * 32,
            original_filename="evidence.pdf",
            page_number=1,
            page_text="injected evidence",
            snippet="injected evidence",
            score=0.1,
            language="en",
            extractor="text_layer",
            document_created_at=datetime.now(UTC),
        )
        return SearchPage(request.query, 1, 1, 5, (match,))


class _FakeLLM:
    async def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
    ) -> ProviderCompletion:
        return ProviderCompletion(
            '{"claims":[{"text":"Evidence says injected.","sources":["S1"]}],'
            '"insufficient_evidence":false}',
            "fake",
            "fake-model",
        )


def test_answer_service_uses_search_and_llm_protocols() -> None:
    search = _FakeSearch()
    service = AnswerService(
        search,  # type: ignore[arg-type]
        _MemoryDocuments(),  # type: ignore[arg-type]
        _FakeLLM(),
        max_retrieval_pages=5,
        max_context_chars=2000,
        max_page_chars=1000,
        max_output_tokens=128,
    )

    result = asyncio.run(service.answer("What evidence is available?"))

    assert search.called
    assert result.answer == "Evidence says injected."
    assert result.citations[0].page_number == 1


class _FakeQueue:
    def __init__(self) -> None:
        self.completed: tuple[ExtractedPage, ...] | None = None
        self.claim = ClaimedJob("job", "document", "c" * 32, 1, "worker")

    def claim_next(self, **kwargs: object) -> ClaimedJob:
        return self.claim

    def complete(
        self,
        job_id: str,
        *,
        worker_id: str,
        pages: tuple[ExtractedPage, ...],
    ) -> None:
        self.completed = pages

    def fail(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("unexpected failure")

    def interrupt(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("unexpected interruption")


class _FakeParser:
    async def parse(self, pdf_path: str | Path) -> ParserResult:
        return ParserResult(
            pages=(_page(),),
            metadata=ParserExecutionMetadata(
                exit_code=0,
                elapsed_seconds=0.0,
                stdout_bytes=0,
                stderr_bytes=0,
                language="en",
            ),
        )


def test_worker_uses_injected_job_storage_and_parser_contracts(tmp_path: Path) -> None:
    settings = _settings(
        tmp_path,
        parser_timeout_seconds=5,
        worker_lease_seconds=10,
    )
    queue = _FakeQueue()
    worker = DocumentWorker(
        settings,
        queue=queue,  # type: ignore[arg-type]
        files=_MemoryStorage(),  # type: ignore[arg-type]
        parser=_FakeParser(),
    )

    assert asyncio.run(worker.run_once())
    assert queue.completed == (_page(),)


def test_api_route_uses_fastapi_provider_dependency_override(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings)
    fake_search = _FakeSearch()
    from app.api.dependencies import get_search_provider

    app.dependency_overrides[get_search_provider] = lambda: fake_search

    async def request() -> httpx.Response:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                return await client.get("/api/v1/search?q=injected")

    response = asyncio.run(request())
    assert response.status_code == 200
    assert response.json()["data"]["total"] == 1
    assert fake_search.called


def test_api_runtime_starts_without_optional_llm_and_closes_database(tmp_path: Path) -> None:
    settings = _settings(tmp_path)

    async def build_and_close() -> tuple[bool, Engine]:
        runtime = await create_api_runtime(settings)
        assert isinstance(runtime.database, DatabaseProvider)
        engine = runtime.engine
        no_llm = runtime.provider_client is None
        await runtime.close()
        return no_llm, engine

    no_llm, engine = asyncio.run(build_and_close())
    assert no_llm
    assert engine.pool.checkedout() == 0


def test_api_runtime_closes_resources_when_llm_adapter_initialization_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(
        tmp_path,
        llm_provider="openai",
        llm_api_key="test-secret",
    )
    clients: list[object] = []
    disposed: list[Engine] = []

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            self.closed = False
            clients.append(self)

        async def aclose(self) -> None:
            self.closed = True

    def fail_provider(*args: object, **kwargs: object) -> None:
        raise RuntimeError("adapter initialization failed")

    from app import composition
    from app.infrastructure import database as database_module

    monkeypatch.setattr(composition.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(composition, "OpenAIChatProvider", fail_provider)
    monkeypatch.setattr(
        database_module,
        "dispose_database_engine",
        lambda engine: disposed.append(engine),
    )

    with pytest.raises(RuntimeError, match="adapter initialization failed"):
        asyncio.run(create_api_runtime(settings))

    assert clients and clients[0].closed
    assert len(disposed) == 1


def test_worker_composition_uses_migrated_database_and_cleans_up(tmp_path: Path) -> None:
    parser = tmp_path / "parser"
    parser.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    parser.chmod(0o755)
    pdfium = tmp_path / "pdfium"
    pdfium.mkdir()
    (pdfium / "libpdfium.so").write_bytes(b"fixture")
    settings = _settings(
        tmp_path,
        parser_executable=parser,
        pdfium_dir=pdfium,
    )
    _migrate(settings.database_path)

    runtime = create_worker_runtime(settings)
    try:
        assert isinstance(runtime.database, DatabaseProvider)
        assert isinstance(runtime.worker, DocumentWorker)
    finally:
        runtime.close()
    assert runtime.engine.pool.checkedout() == 0


def test_worker_composition_rejects_unmigrated_database_and_disposes_engine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = tmp_path / "parser"
    parser.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    parser.chmod(0o755)
    pdfium = tmp_path / "pdfium"
    pdfium.mkdir()
    (pdfium / "libpdfium.so").write_bytes(b"fixture")
    settings = _settings(
        tmp_path,
        parser_executable=parser,
        pdfium_dir=pdfium,
    )
    disposed: list[Engine] = []

    from app.infrastructure import database as database_module

    monkeypatch.setattr(
        database_module,
        "dispose_database_engine",
        lambda engine: disposed.append(engine),
    )
    with pytest.raises(WorkerDatabaseUnavailable):
        create_worker_runtime(settings)
    assert len(disposed) == 1
