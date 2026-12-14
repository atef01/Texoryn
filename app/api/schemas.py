"""Stable response models for system endpoints and API errors."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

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


HealthState = Literal["healthy", "unhealthy", "not_configured", "not_applicable"]


class DependencyStatusData(BaseModel):
    provider: str | None
    configured: bool
    status: HealthState
    message: str


class SemanticIndexHealthData(BaseModel):
    enabled: bool
    embedding_provider: str | None
    embedding_model: str | None
    embedding_dimension: int | None
    embedding_available: bool | None
    vector_store_provider: str | None
    vector_store_available: bool | None
    index_ready: bool
    expected_page_count: int
    indexed_page_count: int
    pending_index_jobs: int
    failed_index_jobs: int
    pending_cleanup_jobs: int
    failed_cleanup_jobs: int
    message: str


class DependencyHealthData(BaseModel):
    database: DependencyStatusData
    storage: DependencyStatusData
    parser: DependencyStatusData
    search: DependencyStatusData
    jobs: DependencyStatusData
    llm: DependencyStatusData
    text_layer: DependencyStatusData
    ocr: DependencyStatusData
    semantic_search: DependencyStatusData
    semantic_index: SemanticIndexHealthData


class DependencyHealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    data: DependencyHealthData


class ReadinessData(BaseModel):
    ready: bool
    dependencies: dict[Literal["database", "storage"], DependencyStatusData]


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    data: ReadinessData


class CapabilityState(BaseModel):
    supported: bool
    configured: bool
    available: bool


class CapabilitySet(BaseModel):
    document_upload: CapabilityState
    document_listing_and_retrieval: CapabilityState
    document_deletion: CapabilityState
    pdf_text_extraction: CapabilityState
    background_document_processing: CapabilityState
    full_text_search: CapabilityState
    cited_rag_answers: CapabilityState
    ocr: CapabilityState
    semantic_search: CapabilityState
    hybrid_search: CapabilityState
    document_collections: CapabilityState
    multi_user_authentication: CapabilityState


class ProviderSelectionData(BaseModel):
    provider: str | None
    configured: bool


class ProviderSelections(BaseModel):
    database: ProviderSelectionData
    storage: ProviderSelectionData
    parser: ProviderSelectionData
    search: ProviderSelectionData
    jobs: ProviderSelectionData
    llm: ProviderSelectionData
    embedding: ProviderSelectionData
    vector_store: ProviderSelectionData


class CapabilityDiscoveryData(BaseModel):
    version: Literal[1] = 1
    capabilities: CapabilitySet
    providers: ProviderSelections


class CapabilityDiscoveryResponse(BaseModel):
    status: Literal["ok"] = "ok"
    data: CapabilityDiscoveryData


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


class AnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=2000)
    document_id: UUID | None = None
    retrieval_mode: Literal["lexical", "semantic"] = "lexical"

    @field_validator("question")
    @classmethod
    def require_non_whitespace_question(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("question must not be empty")
        return normalized


class AnswerCitationMetadata(BaseModel):
    document_id: str
    original_filename: str
    page_number: int


class AnswerData(BaseModel):
    answer: str
    citations: list[AnswerCitationMetadata]
    retrieved_evidence_count: int
    insufficient_evidence: bool
    provider: str | None
    model: str | None


class AnswerResponse(BaseModel):
    status: Literal["ok"] = "ok"
    data: AnswerData


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    status: Literal["error"] = "error"
    error: ErrorDetail
