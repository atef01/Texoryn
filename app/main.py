"""FastAPI application factory and composition root."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import __version__
from app.api.errors import register_error_handlers
from app.api.request_limits import AnswerRequestSizeLimit
from app.api.routes.answers import router as answers_router
from app.api.routes.documents import router as documents_router
from app.api.routes.search import router as search_router
from app.api.routes.system import router as system_router
from app.composition import create_api_runtime
from app.core.config import Settings, get_settings
from app.infrastructure.logging import configure_logging
from app.llm.provider import LLMProvider


def create_app(
    settings: Settings | None = None,
    *,
    llm_provider: LLMProvider | None = None,
) -> FastAPI:
    resolved_settings = settings or get_settings()
    configure_logging(resolved_settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        runtime = await create_api_runtime(
            resolved_settings,
            llm_provider=llm_provider,
        )
        try:
            app.state.database_engine = runtime.engine
            app.state.database_sessions = runtime.sessions
            app.state.processing_queue = runtime.processing_queue
            app.state.search_service = runtime.search_service
            app.state.document_workflow = runtime.document_workflow
            app.state.answer_service = runtime.answer_service
            app.state.system_status = runtime.system_status
            yield
        finally:
            await runtime.close()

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
