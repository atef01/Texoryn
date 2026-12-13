"""Liveness and application-version endpoints."""

from fastapi import APIRouter, Request

from app.api.schemas import HealthResponse, VersionResponse
from app.core.config import Settings
from app.services.system import health_data, version_data

router = APIRouter()


def _settings(request: Request) -> Settings:
    return request.app.state.settings


@router.get("/health", response_model=HealthResponse)
def health(request: Request) -> HealthResponse:
    return HealthResponse(data=health_data(_settings(request)))


@router.get("/version", response_model=VersionResponse)
def version(request: Request) -> VersionResponse:
    return VersionResponse(data=version_data(_settings(request)))
