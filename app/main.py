"""FastAPI application factory and composition root."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import __version__
from app.api.errors import register_error_handlers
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
from app.search.service import SearchService
from app.services.documents import DocumentWorkflow
from app.storage.documents import DocumentService
from app.storage.files import LocalFileStorage


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved_settings = settings or get_settings()
    configure_logging(resolved_settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if resolved_settings.database_path is None:
            raise RuntimeError("database path is not configured")
        engine = create_database_engine(resolved_settings.database_path)
        try:
            with engine.connect() as connection:
                connection.exec_driver_sql("SELECT 1")
            app.state.database_engine = engine
            app.state.database_sessions = create_session_factory(engine)
            app.state.processing_queue = ProcessingQueue(app.state.database_sessions)
            app.state.search_service = SearchService(app.state.database_sessions)
            if resolved_settings.document_storage_dir is None:
                raise RuntimeError("document storage path is not configured")
            app.state.document_workflow = DocumentWorkflow(
                DocumentService(app.state.database_sessions),
                LocalFileStorage(resolved_settings.document_storage_dir),
            )
            yield
        finally:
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
    app.include_router(system_router)
    app.include_router(documents_router)
    app.include_router(search_router)
    register_error_handlers(app)
    return app


app = create_app()
