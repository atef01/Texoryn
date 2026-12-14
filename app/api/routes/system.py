"""Liveness and application-version endpoints."""

from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response

from app.api.dependencies import get_system_status
from app.api.schemas import (
    CapabilityDiscoveryData,
    CapabilityDiscoveryResponse,
    DependencyHealthData,
    DependencyHealthResponse,
    DependencyStatusData,
    HealthResponse,
    ReadinessData,
    ReadinessResponse,
    SemanticIndexHealthData,
    VersionResponse,
)
from app.core.config import Settings
from app.services.health import SystemStatusService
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


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    responses={
        503: {
            "model": ReadinessResponse,
            "description": "A required API dependency is unavailable.",
        }
    },
)
async def readiness(
    response: Response,
    system_status: Annotated[SystemStatusService, Depends(get_system_status)],
) -> ReadinessResponse:
    dependencies = await system_status.check_readiness()
    ready = all(component.status == "healthy" for component in dependencies.values())
    response.status_code = 200 if ready else 503
    return ReadinessResponse(
        status="ready" if ready else "not_ready",
        data=ReadinessData(
            ready=ready,
            dependencies={
                name: DependencyStatusData(**asdict(component))
                for name, component in dependencies.items()
            },
        ),
    )


@router.get("/health/dependencies", response_model=DependencyHealthResponse)
async def dependency_health(
    system_status: Annotated[SystemStatusService, Depends(get_system_status)],
) -> DependencyHealthResponse:
    dependencies = await system_status.check_dependencies()
    return DependencyHealthResponse(
        data=DependencyHealthData(
            **{
                name: DependencyStatusData(**asdict(component))
                for name, component in dependencies.items()
                if name != "semantic_index"
            },
            semantic_index=SemanticIndexHealthData(**dependencies["semantic_index"]),
        )
    )


@router.get("/api/v1/capabilities", response_model=CapabilityDiscoveryResponse)
async def capabilities(
    system_status: Annotated[SystemStatusService, Depends(get_system_status)],
) -> CapabilityDiscoveryResponse:
    report = await system_status.discover_capabilities()
    return CapabilityDiscoveryResponse(data=CapabilityDiscoveryData(**report))
