"""Coordinate document persistence with atomic local-file operations."""

from typing import BinaryIO

from app.persistence.contracts import (
    DocumentNotFoundError,
    DocumentRecord,
    DocumentRepository,
    DocumentServiceError,
    PersistenceError,
)
from app.storage.contracts import (
    DocumentStorage,
    FileStorageError,
    PendingFileDeletion,
)


class DocumentWorkflowError(Exception):
    """A safe, stable failure during filesystem/database coordination."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class DocumentWorkflow:
    """Owns ordering and compensation across document persistence and storage."""

    def __init__(self, documents: DocumentRepository, files: DocumentStorage) -> None:
        self._documents = documents
        self._files = files

    def upload(
        self,
        source: BinaryIO,
        *,
        filename: str | None,
        content_type: str | None,
        max_size_bytes: int,
    ) -> DocumentRecord:
        stored = self._files.store_pdf(
            source,
            filename=filename,
            content_type=content_type,
            max_size_bytes=max_size_bytes,
        )
        try:
            return self._documents.create_document(
                original_filename=filename or "",
                content_type="application/pdf",
                file_size=stored.file_size,
                sha256=stored.sha256,
                storage_key=stored.storage_key,
            )
        except Exception:
            try:
                self._files.remove(stored.storage_key)
            except FileStorageError:
                raise DocumentWorkflowError(
                    "upload_cleanup_failed",
                    "The document could not be recorded and temporary storage cleanup failed.",
                ) from None
            raise DocumentWorkflowError(
                "document_create_failed",
                "The uploaded document could not be recorded.",
            ) from None

    def get_document(self, document_id: str) -> DocumentRecord:
        try:
            return self._documents.get_document(document_id)
        except (DocumentNotFoundError, DocumentServiceError):
            raise
        except PersistenceError:
            raise DocumentWorkflowError(
                "database_error",
                "Document metadata could not be retrieved.",
            ) from None

    def list_documents(
        self,
        *,
        limit: int,
        offset: int,
    ) -> tuple[DocumentRecord, ...]:
        try:
            return self._documents.list_documents(limit=limit, offset=offset)
        except DocumentServiceError:
            raise
        except PersistenceError:
            raise DocumentWorkflowError(
                "database_error",
                "Documents could not be listed.",
            ) from None

    def delete(self, document_id: str) -> None:
        try:
            document = self._documents.get_document(document_id)
        except (DocumentNotFoundError, DocumentServiceError):
            raise
        except PersistenceError:
            raise DocumentWorkflowError(
                "database_error",
                "Document metadata could not be retrieved.",
            ) from None
        pending = self._files.begin_delete(document.storage_key)
        try:
            self._documents.delete_document(document_id)
        except (DocumentNotFoundError, DocumentServiceError):
            self._restore_or_raise(pending)
            raise
        except Exception:
            self._restore_or_raise(pending)
            raise DocumentWorkflowError(
                "document_delete_failed",
                "The document could not be deleted.",
            ) from None
        try:
            self._files.finish_delete(pending)
        except FileStorageError:
            raise DocumentWorkflowError(
                "file_cleanup_failed",
                "The document was deleted, but private file cleanup did not complete.",
            ) from None

    def _restore_or_raise(self, pending: PendingFileDeletion) -> None:
        try:
            self._files.restore_delete(pending)
        except FileStorageError:
            raise DocumentWorkflowError(
                "delete_restore_failed",
                "The document could not be deleted and its file could not be restored.",
            ) from None
