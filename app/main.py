"""FastAPI application factory and composition root."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from app import __version__
from app.api.errors import register_error_handlers
from app.api.request_limits import AnswerRequestSizeLimit
from app.api.routes.answers import router as answers_router
from app.api.routes.documents import router as documents_router
from app.api.routes.search import router as search_router
from app.api.routes.system import router as system_router
from app.core.config import Settings, get_settings
from app.infrastructure.database import (
    create_database_engine,
    create_session_factory,
    dispose_database_engine,
)
from app.infrastructure.logging import configure_logging
from app.ingestion.queue import ProcessingQueue
from app.llm.openai import OpenAIChatProvider
from app.llm.provider import LLMProvider
from app.retrieval.service import AnswerService
from app.search.service import SearchService
from app.services.documents import DocumentWorkflow
from app.storage.documents import DocumentService
from app.storage.files import LocalFileStorage


def create_app(
    settings: Settings | None = None,
    *,
    llm_provider: LLMProvider | None = None,
) -> FastAPI:
    resolved_settings = settings or get_settings()
    configure_logging(resolved_settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if resolved_settings.database_path is None:
            raise RuntimeError("database path is not configured")
        engine = create_database_engine(resolved_settings.database_path)
        provider_client: httpx.AsyncClient | None = None
        try:
            with engine.connect() as connection:
                connection.exec_driver_sql("SELECT 1")
            app.state.database_engine = engine
            app.state.database_sessions = create_session_factory(engine)
            app.state.processing_queue = ProcessingQueue(app.state.database_sessions)
            app.state.search_service = SearchService(app.state.database_sessions)
            resolved_provider = llm_provider
            if (
                resolved_provider is None
                and resolved_settings.llm_provider == "openai"
                and resolved_settings.llm_api_key is not None
            ):
                provider_client = httpx.AsyncClient(
                    timeout=httpx.Timeout(resolved_settings.llm_timeout_seconds),
                    limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
                    follow_redirects=False,
                )
                resolved_provider = OpenAIChatProvider(
                    provider_client,
                    api_key=resolved_settings.llm_api_key.get_secret_value(),
                    model=resolved_settings.llm_model,
                )
            if resolved_settings.document_storage_dir is None:
                raise RuntimeError("document storage path is not configured")
            document_service = DocumentService(app.state.database_sessions)
            app.state.document_workflow = DocumentWorkflow(
                document_service,
                LocalFileStorage(resolved_settings.document_storage_dir),
            )
            app.state.answer_service = AnswerService(
                app.state.search_service,
                document_service,
                resolved_provider,
                max_retrieval_pages=resolved_settings.rag_max_retrieval_pages,
                max_context_chars=resolved_settings.rag_max_context_chars,
                max_page_chars=resolved_settings.rag_max_page_chars,
                max_output_tokens=resolved_settings.llm_max_output_tokens,
            )
            yield
        finally:
            if provider_client is not None:
                await provider_client.aclose()
            dispose_database_engine(engine)

    app = FastAPI(
        title="Texoryn",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if resolved_settings.api_docs_enabled else None,
        redoc_url="/redoc" if resolved_settings.api_docs_enabled else None,
        openapi_url="/openapi.json" if resolved_settings.api_docs_enabled else None,
    )
    app.state.settings = resolved_settings
    app.add_middleware(AnswerRequestSizeLimit, max_bytes=16 * 1024)
    app.include_router(system_router)
    app.include_router(documents_router)
    app.include_router(search_router)
    app.include_router(answers_router)
    register_error_handlers(app)
    return app


app = create_app()
