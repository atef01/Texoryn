"""Explicit API and worker composition roots for current adapters."""

from dataclasses import dataclass

import httpx
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.embeddings.providers import SemanticProviders
from app.embeddings.worker import EmbeddingIndexWorker
from app.infrastructure.database import create_database_provider
from app.ingestion.queue import ProcessingQueue
from app.ingestion.worker import DocumentWorker
from app.llm.openai import OpenAIChatProvider
from app.llm.provider import LLMProvider
from app.parsers.rust import RustParserAdapter
from app.persistence.contracts import DatabaseProvider
from app.retrieval.service import AnswerService
from app.search.contracts import SearchProvider
from app.search.orchestrator import SearchOrchestrator
from app.search.postgresql import PostgreSQLSearchService
from app.search.semantic import SemanticSearchService
from app.search.service import SearchService
from app.services.documents import DocumentWorkflow
from app.services.health import SystemStatusService
from app.storage.documents import DocumentService
from app.storage.files import LocalFileStorage


@dataclass(slots=True)
class ApiRuntime:
    """Process-owned API adapters and services with explicit cleanup."""

    database: DatabaseProvider
    engine: Engine
    sessions: sessionmaker[Session]
    processing_queue: ProcessingQueue
    search_service: SearchProvider
    document_workflow: DocumentWorkflow
    answer_service: AnswerService
    system_status: SystemStatusService
    provider_client: httpx.AsyncClient | None

    async def close(self) -> None:
        try:
            if self.provider_client is not None:
                await self.provider_client.aclose()
        finally:
            self.database.close()


@dataclass(slots=True)
class WorkerRuntime:
    """Process-owned worker runtime with explicit database cleanup."""

    database: DatabaseProvider
    engine: Engine
    worker: DocumentWorker
    provider_client: httpx.AsyncClient | None

    def close(self) -> None:
        self.database.close()


class WorkerDatabaseUnavailable(RuntimeError):
    """The worker database is unavailable or has not been migrated."""


async def create_api_runtime(
    settings: Settings,
    *,
    llm_provider: LLMProvider | None = None,
) -> ApiRuntime:
    """Construct the API dependency graph and release partial resources on failure."""
    if settings.database_provider == "sqlite" and settings.database_path is None:
        raise RuntimeError("database path is not configured")
    if settings.document_storage_dir is None:
        raise RuntimeError("document storage path is not configured")

    database = create_database_provider(settings)
    engine = database.engine
    provider_client: httpx.AsyncClient | None = None
    try:
        database.check_connection()
        sessions = database.sessions
        document_repository = DocumentService(sessions)
        processing_queue = ProcessingQueue(sessions)
        search_adapter = (
            SearchService(sessions)
            if settings.search_provider == "sqlite_fts"
            else PostgreSQLSearchService(sessions)
        )
        resolved_provider = llm_provider
        needs_embedding_http = settings.semantic_enabled and settings.embedding_provider in {
            "openai",
            "ollama",
        }
        needs_llm_http = (
            resolved_provider is None
            and settings.llm_provider == "openai"
            and settings.llm_api_key is not None
        )
        if needs_embedding_http or needs_llm_http:
            provider_client = httpx.AsyncClient(
                timeout=httpx.Timeout(
                    max(settings.llm_timeout_seconds, settings.embedding_timeout_seconds)
                ),
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
                follow_redirects=False,
            )
        semantic_search = None
        semantic_providers = None
        if settings.semantic_enabled:
            semantic_providers = SemanticProviders(settings, engine, http_client=provider_client)
            semantic_search = SemanticSearchService(settings, sessions, semantic_providers)
        search_service = SearchOrchestrator(search_adapter, semantic_search)
        storage = LocalFileStorage(settings.document_storage_dir)
        parser = RustParserAdapter(settings)
        document_workflow = DocumentWorkflow(document_repository, storage)

        if (
            resolved_provider is None
            and settings.llm_provider == "openai"
            and settings.llm_api_key is not None
        ):
            if provider_client is None:
                provider_client = httpx.AsyncClient(
                    timeout=httpx.Timeout(settings.llm_timeout_seconds),
                    limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
                    follow_redirects=False,
                )
            resolved_provider = OpenAIChatProvider(
                provider_client,
                api_key=settings.llm_api_key.get_secret_value(),
                model=settings.llm_model,
            )

        answer_service = AnswerService(
            search_service,
            document_repository,
            resolved_provider,
            max_retrieval_pages=settings.rag_max_retrieval_pages,
            max_context_chars=settings.rag_max_context_chars,
            max_page_chars=settings.rag_max_page_chars,
            max_output_tokens=settings.llm_max_output_tokens,
        )
        system_status = SystemStatusService(
            settings,
            database=database,
            storage=storage,
            parser=parser,
            search=search_service,
            jobs=processing_queue,
            sessions=sessions,
            semantic_providers=semantic_providers,
        )
        return ApiRuntime(
            database=database,
            engine=engine,
            sessions=sessions,
            processing_queue=processing_queue,
            search_service=search_service,
            document_workflow=document_workflow,
            answer_service=answer_service,
            system_status=system_status,
            provider_client=provider_client,
        )
    except BaseException:
        try:
            if provider_client is not None:
                await provider_client.aclose()
        finally:
            database.close()
        raise


def create_worker_runtime(settings: Settings) -> WorkerRuntime:
    """Construct the worker graph from the same settings used by the API."""
    if settings.database_provider == "sqlite" and settings.database_path is None:
        raise ValueError("database path is not configured")
    if settings.document_storage_dir is None:
        raise ValueError("document storage path is not configured")
    if settings.parser_executable is None or settings.pdfium_dir is None:
        raise ValueError("parser executable and PDFium directory are required")

    database = create_database_provider(settings)
    engine = database.engine
    try:
        database.verify_processing_schema()
        sessions = database.sessions
        provider_client = None
        semantic_index_worker = None
        if settings.semantic_enabled:
            if settings.embedding_provider in {"openai", "ollama"}:
                provider_client = httpx.AsyncClient(
                    timeout=httpx.Timeout(settings.embedding_timeout_seconds),
                    limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
                    follow_redirects=False,
                )
            providers = SemanticProviders(settings, engine, http_client=provider_client)
            semantic_index_worker = EmbeddingIndexWorker(settings, sessions, providers)
        worker = DocumentWorker(
            settings,
            queue=ProcessingQueue(sessions),
            files=LocalFileStorage(settings.document_storage_dir),
            parser=RustParserAdapter(settings),
            semantic_index_worker=semantic_index_worker,
        )
        return WorkerRuntime(
            database=database,
            engine=engine,
            worker=worker,
            provider_client=provider_client,
        )
    except SQLAlchemyError:
        database.close()
        raise WorkerDatabaseUnavailable from None
    except BaseException:
        database.close()
        raise
