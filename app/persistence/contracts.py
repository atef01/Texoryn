"""Application-facing persistence contracts and document state errors."""

from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from app.parsers.models import ExtractedPage, ParserLanguage


class DocumentStatus(StrEnum):
    UPLOADED = "uploaded"
    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class DocumentServiceError(ValueError):
    """Base error for invalid document-service requests."""


class DocumentNotFoundError(DocumentServiceError):
    """Requested document does not exist."""


class InvalidStatusTransitionError(DocumentServiceError):
    """Requested document state change is not allowed."""


class DocumentBusyError(DocumentServiceError):
    """Document cannot be deleted while processing work is active."""


class PersistenceError(RuntimeError):
    """A safe, backend-independent persistence failure."""


@runtime_checkable
class DatabaseProvider(Protocol):
    """Relational database connection/schema checks and process-owned cleanup."""

    def check_connection(self) -> None: ...

    def check_application_schema(self) -> bool: ...

    def verify_processing_schema(self) -> None: ...

    def close(self) -> None: ...


@runtime_checkable
class DocumentRecord(Protocol):
    """Application-visible document fields; implementations may be ORM-backed."""

    id: str
    original_filename: str
    storage_key: str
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


@runtime_checkable
class DocumentPageRecord(Protocol):
    """Application-visible page fields used by persistence callers."""

    id: str
    document_id: str
    page_number: int
    text: str
    text_norm: str
    language: str
    extractor: str
    created_at: datetime


@runtime_checkable
class DocumentRepository(Protocol):
    """Transactional document and page operations required by application services."""

    def create_document(
        self,
        *,
        original_filename: str,
        content_type: str,
        file_size: int,
        sha256: str,
        language: ParserLanguage = "auto",
        storage_key: str | None = None,
    ) -> DocumentRecord: ...

    def get_document(self, document_id: str) -> DocumentRecord: ...

    def list_documents(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[DocumentRecord, ...]: ...

    def transition_status(
        self,
        document_id: str,
        status: DocumentStatus,
        *,
        error_code: str | None = None,
    ) -> DocumentRecord: ...

    def save_extracted_pages(
        self,
        document_id: str,
        pages: Sequence[ExtractedPage],
    ) -> DocumentRecord: ...

    def get_pages(self, document_id: str) -> tuple[DocumentPageRecord, ...]: ...

    def delete_document(self, document_id: str) -> None: ...
