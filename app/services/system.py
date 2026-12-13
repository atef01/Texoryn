"""System information used by the health and version endpoints."""

from app import __version__
from app.core.config import Settings


def health_data(settings: Settings) -> dict[str, str]:
    return {"service": "texoryn", "environment": settings.environment}


def version_data(settings: Settings) -> dict[str, str]:
    return {
        "service": "texoryn",
        "version": __version__,
        "environment": settings.environment,
    }
