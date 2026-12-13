"""Stable response models for system endpoints and API errors."""

from datetime import datetime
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


class DocumentMetadata(BaseModel):
    id: str
    original_filename: str
    content_type: str
    file_size: int
    sha256: str
    status: str
    page_count: int | None
    language: str
    extractor: str | None
    created_at: datetime
    updated_at: datetime
    processed_at: datetime | None
    error_code: str | None


class DocumentResponse(BaseModel):
    status: Literal["ok"] = "ok"
    data: DocumentMetadata


class DocumentListData(BaseModel):
    documents: list[DocumentMetadata]
    limit: int
    offset: int


class DocumentListResponse(BaseModel):
    status: Literal["ok"] = "ok"
    data: DocumentListData


class DocumentDeleted(BaseModel):
    id: str


class DocumentDeletedResponse(BaseModel):
    status: Literal["ok"] = "ok"
    data: DocumentDeleted


class ProcessingJobMetadata(BaseModel):
    id: str
    document_id: str
    status: Literal["queued", "processing", "completed", "failed"]
    attempt_count: int
    max_attempts: int
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None
    error_code: str | None


class ProcessingJobResponse(BaseModel):
    status: Literal["ok"] = "ok"
    data: ProcessingJobMetadata


class SearchResultMetadata(BaseModel):
    document_id: str
    original_filename: str
    page_number: int
    snippet: str
    relevance_score: float
    language: str
    extractor: str
    document_created_at: datetime


class SearchData(BaseModel):
    query: str
    total: int
    page: int
    page_size: int
    results: list[SearchResultMetadata]


class SearchResponse(BaseModel):
    status: Literal["ok"] = "ok"
    data: SearchData


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    status: Literal["error"] = "error"
    error: ErrorDetail
