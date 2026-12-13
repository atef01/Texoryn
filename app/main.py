"""FastAPI application factory and composition root."""

from fastapi import FastAPI

from app import __version__
from app.api.errors import register_error_handlers
from app.api.routes.system import router as system_router
from app.core.config import Settings, get_settings
from app.infrastructure.logging import configure_logging


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved_settings = settings or get_settings()
    configure_logging(resolved_settings.log_level)

    app = FastAPI(
        title="Texoryn",
        version=__version__,
        docs_url="/docs" if resolved_settings.api_docs_enabled else None,
        redoc_url="/redoc" if resolved_settings.api_docs_enabled else None,
        openapi_url="/openapi.json" if resolved_settings.api_docs_enabled else None,
    )
    app.state.settings = resolved_settings
    app.include_router(system_router)
    register_error_handlers(app)
    return app


app = create_app()
