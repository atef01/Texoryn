"""Transactional services for document metadata and extracted pages."""

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.embeddings.indexing import (
    enqueue_document_cleanup,
    enqueue_document_indexing,
    enqueue_page_cleanup,
    lock_semantic_index_state,
)
from app.parsers.models import ExtractedPage, ParserLanguage
from app.persistence.contracts import (
    DocumentBusyError,
    DocumentNotFoundError,
    DocumentPageRecord,
    DocumentRecord,
    DocumentRepository,
    DocumentServiceError,
    DocumentStatus,
    InvalidStatusTransitionError,
    PersistenceError,
)
from app.storage.models import Document, DocumentPage

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_STORAGE_KEY_RE = re.compile(r"^[0-9a-f]{32}$")
_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,99}$")
_LANGUAGES = frozenset({"ar", "fr", "en", "auto"})
_EXTRACTORS = frozenset({"text_layer", "ocr"})


_ALLOWED_TRANSITIONS = {
    DocumentStatus.UPLOADED: frozenset(
        {DocumentStatus.QUEUED, DocumentStatus.PROCESSING, DocumentStatus.FAILED}
    ),
    DocumentStatus.QUEUED: frozenset({DocumentStatus.PROCESSING, DocumentStatus.FAILED}),
    DocumentStatus.PROCESSING: frozenset({DocumentStatus.QUEUED, DocumentStatus.FAILED}),
    DocumentStatus.COMPLETED: frozenset({DocumentStatus.QUEUED}),
    DocumentStatus.FAILED: frozenset({DocumentStatus.QUEUED}),
}


class DocumentService(DocumentRepository):
    """SQLAlchemy document repository with explicit per-operation transactions."""

    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def create_document(
        self,
        *,
        original_filename: str,
        content_type: str,
        file_size: int,
        sha256: str,
        language: ParserLanguage = "auto",
        storage_key: str | None = None,
    ) -> Document:
        filename = self._validate_filename(original_filename)
        if not isinstance(content_type, str) or not content_type or len(content_type) > 127:
            raise DocumentServiceError(
                "content_type must be a non-empty value of at most 127 chars"
            )
        if type(file_size) is not int or file_size <= 0:
            raise DocumentServiceError("file_size must be a positive integer")
        if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
            raise DocumentServiceError("sha256 must contain exactly 64 hexadecimal characters")
        if not isinstance(language, str) or language not in _LANGUAGES:
            raise DocumentServiceError("language is unsupported")
        if storage_key is None:
            storage_key = uuid4().hex
        elif not isinstance(storage_key, str) or not _STORAGE_KEY_RE.fullmatch(storage_key):
            raise DocumentServiceError("storage_key must be a generated UUID hex value")

        document = Document(
            original_filename=filename,
            storage_key=storage_key,
            content_type=content_type,
            file_size=file_size,
            sha256=sha256.lower(),
            language=language,
            status=DocumentStatus.UPLOADED,
        )
        try:
            with self._sessions.begin() as session:
                session.add(document)
                session.flush()
        except SQLAlchemyError:
            raise PersistenceError("document persistence is unavailable") from None
        return document

    def get_document(self, document_id: str) -> DocumentRecord:
        identifier = self._validate_identifier(document_id)
        try:
            with self._sessions() as session:
                document = session.get(Document, identifier)
                if document is None:
                    raise DocumentNotFoundError("document was not found")
                return document
        except SQLAlchemyError:
            raise PersistenceError("document persistence is unavailable") from None

    def list_documents(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[DocumentRecord, ...]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise DocumentServiceError("limit must be between 1 and 100")
        if type(offset) is not int or offset < 0:
            raise DocumentServiceError("offset must be a non-negative integer")
        statement = (
            select(Document)
            .order_by(Document.created_at.desc(), Document.id)
            .limit(limit)
            .offset(offset)
        )
        try:
            with self._sessions() as session:
                return tuple(session.scalars(statement))
        except SQLAlchemyError:
            raise PersistenceError("document persistence is unavailable") from None

    def transition_status(
        self,
        document_id: str,
        status: DocumentStatus,
        *,
        error_code: str | None = None,
    ) -> DocumentRecord:
        identifier = self._validate_identifier(document_id)
        try:
            target_status = DocumentStatus(status)
        except (TypeError, ValueError):
            raise InvalidStatusTransitionError("status is unsupported") from None
        if target_status == DocumentStatus.FAILED:
            if not isinstance(error_code, str) or not _ERROR_CODE_RE.fullmatch(error_code):
                raise DocumentServiceError("failed documents require a safe structured error_code")
        elif error_code is not None:
            raise DocumentServiceError("error_code is only valid for failed documents")

        try:
            with self._sessions.begin() as session:
                document = session.get(Document, identifier)
                if document is None:
                    raise DocumentNotFoundError("document was not found")
                current_status = DocumentStatus(document.status)
                if target_status == current_status:
                    return document
                if target_status not in _ALLOWED_TRANSITIONS[current_status]:
                    raise InvalidStatusTransitionError(
                        f"cannot transition document from {current_status} to {target_status}"
                    )
                document.status = target_status.value
                document.error_code = error_code
                document.updated_at = datetime.now(UTC)
                session.flush()
            return document
        except SQLAlchemyError:
            raise PersistenceError("document persistence is unavailable") from None

    def save_extracted_pages(
        self,
        document_id: str,
        pages: Sequence[ExtractedPage],
    ) -> DocumentRecord:
        identifier = self._validate_identifier(document_id)
        page_data = self._validate_pages(pages)
        try:
            with self._sessions.begin() as session:
                return persist_extracted_pages(session, identifier, page_data)
        except SQLAlchemyError:
            raise PersistenceError("document persistence is unavailable") from None

    def get_pages(self, document_id: str) -> tuple[DocumentPageRecord, ...]:
        identifier = self._validate_identifier(document_id)
        try:
            with self._sessions() as session:
                if session.get(Document, identifier) is None:
                    raise DocumentNotFoundError("document was not found")
                statement = (
                    select(DocumentPage)
                    .where(DocumentPage.document_id == identifier)
                    .order_by(DocumentPage.page_number)
                )
                return tuple(session.scalars(statement))
        except SQLAlchemyError:
            raise PersistenceError("document persistence is unavailable") from None

    def delete_document(self, document_id: str) -> None:
        identifier = self._validate_identifier(document_id)
        try:
            with self._sessions.begin() as session:
                document = session.get(Document, identifier)
                if document is None:
                    raise DocumentNotFoundError("document was not found")
                if document.status in {DocumentStatus.QUEUED, DocumentStatus.PROCESSING}:
                    raise DocumentBusyError("document processing is active")
                state = lock_semantic_index_state(session)
                state.page_epoch += 1
                state.updated_at = datetime.now(UTC)
                enqueue_document_cleanup(session, identifier)
                session.delete(document)
                session.flush()
        except SQLAlchemyError:
            raise PersistenceError("document persistence is unavailable") from None

    @staticmethod
    def _validate_identifier(value: str) -> str:
        if not isinstance(value, str):
            raise DocumentServiceError("document identifier must be a UUID")
        try:
            identifier = UUID(value)
        except (TypeError, ValueError, AttributeError):
            raise DocumentServiceError("document identifier must be a UUID") from None
        if value.lower() not in {identifier.hex, str(identifier)}:
            raise DocumentServiceError("document identifier must be a UUID")
        return identifier.hex

    @staticmethod
    def _validate_filename(value: str) -> str:
        if (
            not isinstance(value, str)
            or not value
            or len(value) > 255
            or value in {".", ".."}
            or "/" in value
            or "\\" in value
            or "\x00" in value
            or any(ord(char) < 32 for char in value)
        ):
            raise DocumentServiceError("original_filename must be a safe filename")
        return value

    @staticmethod
    def _validate_pages(pages: Sequence[ExtractedPage]) -> tuple[ExtractedPage, ...]:
        return validate_extracted_pages(pages)


def validate_extracted_pages(pages: Sequence[ExtractedPage]) -> tuple[ExtractedPage, ...]:
    """Validate a complete parser result before opening a persistence transaction."""
    if not pages:
        raise DocumentServiceError("at least one page record is required")
    if any(not isinstance(page, ExtractedPage) for page in pages):
        raise DocumentServiceError("page records must use the extracted-page model")
    page_count = len(pages)
    expected_language = pages[0].language
    validated: list[ExtractedPage] = []
    for expected_number, page in enumerate(pages, start=1):
        if (
            type(page.page) is not int
            or page.page != expected_number
            or type(page.page_count) is not int
            or page.page_count != page_count
        ):
            raise DocumentServiceError(
                "page records must be contiguous and have a consistent count"
            )
        if (
            not isinstance(page.language, str)
            or page.language not in _LANGUAGES
            or page.language != expected_language
        ):
            raise DocumentServiceError("page records must use one supported language")
        if (
            not isinstance(page.extractor, str)
            or page.extractor not in _EXTRACTORS
            or type(page.ocr) is not bool
            or page.ocr != (page.extractor == "ocr")
        ):
            raise DocumentServiceError("page extractor and OCR flag are inconsistent")
        if type(page.text) is not str or type(page.text_norm) is not str:
            raise DocumentServiceError("page text fields must be strings")
        expected_norm = " ".join(part for line in page.text.split("\n") if (part := line.strip()))
        if page.text_norm != expected_norm:
            raise DocumentServiceError("page text_norm is not normalized")
        validated.append(page)
    return tuple(validated)


def persist_extracted_pages(
    session: Session,
    document_id: str,
    pages: Sequence[ExtractedPage],
) -> Document:
    """Persist an already validated page set inside the caller's transaction."""
    page_data = tuple(pages)
    language = page_data[0].language
    extractors = {page.extractor for page in page_data}
    document_extractor = next(iter(extractors)) if len(extractors) == 1 else "mixed"

    document = session.get(Document, document_id)
    if document is None:
        raise DocumentNotFoundError("document was not found")
    if document.status != DocumentStatus.PROCESSING:
        raise InvalidStatusTransitionError("pages can only be saved while a document is processing")
    state = lock_semantic_index_state(session)
    state.page_epoch += 1
    state.updated_at = datetime.now(UTC)
    existing_pages = {
        page.page_number: page
        for page in session.scalars(
            select(DocumentPage).where(DocumentPage.document_id == document_id)
        )
    }
    deleted_page_ids: list[str] = []
    for parsed_page in page_data:
        stored_page = existing_pages.pop(parsed_page.page, None)
        if stored_page is None:
            stored_page = DocumentPage(
                document_id=document_id,
                page_number=parsed_page.page,
                text=parsed_page.text,
                text_norm=parsed_page.text_norm,
                language=parsed_page.language,
                extractor=parsed_page.extractor,
            )
            session.add(stored_page)
        else:
            stored_page.text = parsed_page.text
            stored_page.text_norm = parsed_page.text_norm
            stored_page.language = parsed_page.language
            stored_page.extractor = parsed_page.extractor
    for stale_page in existing_pages.values():
        deleted_page_ids.append(stale_page.id)
        session.delete(stale_page)
    enqueue_page_cleanup(session, document_id, tuple(deleted_page_ids))
    now = datetime.now(UTC)
    document.page_count = len(page_data)
    document.language = language
    document.extractor = document_extractor
    document.status = DocumentStatus.COMPLETED
    document.processed_at = now
    document.updated_at = now
    document.error_code = None
    session.flush()
    enqueue_document_indexing(
        session,
        document_id,
        page_epoch=state.page_epoch,
    )
    return document
