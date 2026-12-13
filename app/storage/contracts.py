"""Application-facing contracts for private document storage."""

from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol, runtime_checkable


class FileStorageError(Exception):
    """A safe storage failure without filesystem or provider details."""


class StoredFileMissingError(FileStorageError):
    """A document's generated storage object is missing."""


@dataclass(frozen=True)
class StoredFile:
    storage_key: str
    file_size: int
    sha256: str


@dataclass(frozen=True)
class PendingFileDeletion:
    storage_key: str
    tombstone_key: str | None


@runtime_checkable
class DocumentStorage(Protocol):
    """Store, resolve, and compensate private document-file operations."""

    def check_available(self) -> bool: ...

    def store_pdf(
        self,
        source: BinaryIO,
        *,
        filename: str | None,
        content_type: str | None,
        max_size_bytes: int,
    ) -> StoredFile: ...

    def resolve_for_read(self, storage_key: str) -> Path: ...

    def remove(self, storage_key: str) -> None: ...

    def begin_delete(self, storage_key: str) -> PendingFileDeletion: ...

    def restore_delete(self, pending: PendingFileDeletion) -> None: ...

    def finish_delete(self, pending: PendingFileDeletion) -> None: ...
