"""Stable response models for system endpoints and API errors."""

from typing import Literal

from pydantic import BaseModel

from app.core.config import Environment


class HealthData(BaseModel):
    service: Literal["texoryn"] = "texoryn"
    environment: Environment


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    data: HealthData


class VersionData(BaseModel):
    service: Literal["texoryn"] = "texoryn"
    version: str
    environment: Environment


class VersionResponse(BaseModel):
    status: Literal["ok"] = "ok"
    data: VersionData


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    status: Literal["error"] = "error"
    error: ErrorDetail
