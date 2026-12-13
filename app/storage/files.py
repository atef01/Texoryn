"""Private, atomic local storage for uploaded PDF files."""

import hashlib
import os
import re
import stat
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from app.storage.contracts import (
    DocumentStorage,
    FileStorageError,
    PendingFileDeletion,
    StoredFile,
    StoredFileMissingError,
)

_STORAGE_KEY_RE = re.compile(r"^[0-9a-f]{32}$")
_PDF_SIGNATURE = b"%PDF-"
_HEADER_SCAN_BYTES = 1024
_READ_CHUNK_BYTES = 64 * 1024


class UploadRejectedError(Exception):
    """A safe, client-correctable upload validation failure."""

    def __init__(self, code: str, message: str, status_code: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class LocalFileStorage(DocumentStorage):
    """Store generated-key files under one private, non-public directory."""

    def __init__(self, root: Path) -> None:
        root = root.expanduser()
        if not root.is_absolute():
            raise ValueError("storage root must be absolute")
        self._root = root

    def check_available(self) -> bool:
        """Check storage accessibility without creating files or changing permissions."""
        try:
            root_info = os.lstat(self._root)
        except FileNotFoundError:
            parent = self._root.parent
            while not parent.exists():
                parent = parent.parent
            try:
                parent_info = parent.stat()
            except OSError:
                return False
            return stat.S_ISDIR(parent_info.st_mode) and os.access(
                parent,
                os.R_OK | os.W_OK | os.X_OK,
            )
        except OSError:
            return False
        if not stat.S_ISDIR(root_info.st_mode):
            return False
        try:
            root_fd = os.open(
                self._root,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            )
        except OSError:
            return False
        try:
            return stat.S_ISDIR(os.fstat(root_fd).st_mode) and os.access(
                self._root,
                os.R_OK | os.W_OK | os.X_OK,
            )
        finally:
            os.close(root_fd)

    def store_pdf(
        self,
        source: BinaryIO,
        *,
        filename: str | None,
        content_type: str | None,
        max_size_bytes: int,
    ) -> StoredFile:
        _validate_upload_metadata(filename, content_type)
        if type(max_size_bytes) is not int or max_size_bytes <= 0:
            raise ValueError("maximum upload size must be a positive integer")

        root_fd = self._open_root()
        temporary_name = f".upload-{uuid4().hex}"
        temporary_exists = False
        published_key: str | None = None
        successful = False
        try:
            try:
                file_fd = os.open(
                    temporary_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                    dir_fd=root_fd,
                )
            except FileExistsError:
                temporary_name = f".upload-{uuid4().hex}"
                file_fd = os.open(
                    temporary_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                    dir_fd=root_fd,
                )
            temporary_exists = True

            digest = hashlib.sha256()
            file_size = 0
            header = bytearray()
            with os.fdopen(file_fd, "wb") as target:
                while True:
                    chunk = source.read(_READ_CHUNK_BYTES)
                    if not isinstance(chunk, bytes):
                        raise UploadRejectedError(
                            "invalid_upload",
                            "The uploaded file could not be read as binary data.",
                            422,
                        )
                    if not chunk:
                        break
                    file_size += len(chunk)
                    if file_size > max_size_bytes:
                        raise UploadRejectedError(
                            "upload_too_large",
                            "The uploaded file exceeds the configured size limit.",
                            413,
                        )
                    if len(header) < _HEADER_SCAN_BYTES:
                        header.extend(chunk[: _HEADER_SCAN_BYTES - len(header)])
                        if len(header) == _HEADER_SCAN_BYTES and _PDF_SIGNATURE not in header:
                            raise UploadRejectedError(
                                "invalid_pdf",
                                "The uploaded file does not have a PDF signature.",
                                422,
                            )
                    digest.update(chunk)
                    target.write(chunk)
                if file_size == 0:
                    raise UploadRejectedError("empty_file", "The uploaded file is empty.", 422)
                if _PDF_SIGNATURE not in header:
                    raise UploadRejectedError(
                        "invalid_pdf",
                        "The uploaded file does not have a PDF signature.",
                        422,
                    )
                target.flush()
                os.fsync(target.fileno())

            for _ in range(5):
                storage_key = uuid4().hex
                try:
                    os.link(
                        temporary_name,
                        storage_key,
                        src_dir_fd=root_fd,
                        dst_dir_fd=root_fd,
                        follow_symlinks=False,
                    )
                except FileExistsError:
                    continue
                published_key = storage_key
                break
            if published_key is None:
                raise FileStorageError("could not allocate a unique storage key")

            os.unlink(temporary_name, dir_fd=root_fd)
            temporary_exists = False
            os.fsync(root_fd)
            successful = True
            return StoredFile(
                storage_key=published_key,
                file_size=file_size,
                sha256=digest.hexdigest(),
            )
        except (UploadRejectedError, FileStorageError):
            raise
        except OSError:
            raise FileStorageError("the uploaded file could not be stored") from None
        except Exception:
            raise FileStorageError("the uploaded file could not be stored") from None
        finally:
            try:
                if not successful:
                    self._cleanup_upload(
                        root_fd,
                        temporary_name,
                        temporary_exists,
                        published_key,
                    )
            finally:
                os.close(root_fd)

    def remove(self, storage_key: str) -> None:
        """Remove one generated-key file without following links."""
        key = _validate_storage_key(storage_key)
        root_fd = self._open_root()
        try:
            try:
                file_info = os.stat(key, dir_fd=root_fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            if not stat.S_ISREG(file_info.st_mode):
                raise FileStorageError("stored file is not a regular file")
            os.unlink(key, dir_fd=root_fd)
            os.fsync(root_fd)
        except FileStorageError:
            raise
        except OSError:
            raise FileStorageError("stored file could not be removed") from None
        finally:
            os.close(root_fd)

    def resolve_for_read(self, storage_key: str) -> Path:
        """Return a verified regular file path for internal parser execution."""
        key = _validate_storage_key(storage_key)
        root_fd = self._open_root()
        try:
            try:
                file_info = os.stat(key, dir_fd=root_fd, follow_symlinks=False)
            except FileNotFoundError:
                raise StoredFileMissingError("stored PDF is missing") from None
            if not stat.S_ISREG(file_info.st_mode):
                raise FileStorageError("stored PDF is not a regular file")
            root = self._root.resolve(strict=True)
            path = (root / key).resolve(strict=True)
            if path.parent != root or not stat.S_ISREG(path.stat().st_mode):
                raise FileStorageError("stored PDF is outside private storage")
            return path
        except FileStorageError:
            raise
        except OSError:
            raise FileStorageError("stored PDF is unavailable") from None
        finally:
            os.close(root_fd)

    def begin_delete(self, storage_key: str) -> PendingFileDeletion:
        """Move a stored file to a private tombstone so a DB failure can restore it."""
        key = _validate_storage_key(storage_key)
        root_fd = self._open_root()
        try:
            try:
                file_info = os.stat(key, dir_fd=root_fd, follow_symlinks=False)
            except FileNotFoundError:
                return PendingFileDeletion(storage_key=key, tombstone_key=None)
            if not stat.S_ISREG(file_info.st_mode):
                raise FileStorageError("stored file is not a regular file")

            for _ in range(5):
                tombstone = f".delete-{uuid4().hex}"
                try:
                    os.link(
                        key,
                        tombstone,
                        src_dir_fd=root_fd,
                        dst_dir_fd=root_fd,
                        follow_symlinks=False,
                    )
                except FileExistsError:
                    continue
                break
            else:
                raise FileStorageError("could not allocate a deletion tombstone")

            try:
                os.unlink(key, dir_fd=root_fd)
            except OSError:
                try:
                    os.unlink(tombstone, dir_fd=root_fd)
                except OSError:
                    pass
                raise
            try:
                os.fsync(root_fd)
            except OSError:
                try:
                    os.link(
                        tombstone,
                        key,
                        src_dir_fd=root_fd,
                        dst_dir_fd=root_fd,
                        follow_symlinks=False,
                    )
                    os.unlink(tombstone, dir_fd=root_fd)
                except OSError:
                    raise FileStorageError(
                        "stored file could not be restored after a storage failure"
                    ) from None
                raise
            return PendingFileDeletion(storage_key=key, tombstone_key=tombstone)
        except FileStorageError:
            raise
        except OSError:
            raise FileStorageError("stored file could not be prepared for deletion") from None
        finally:
            os.close(root_fd)

    def restore_delete(self, pending: PendingFileDeletion) -> None:
        """Restore a file hidden by begin_delete after a database failure."""
        if pending.tombstone_key is None:
            return
        root_fd = self._open_root()
        try:
            os.link(
                pending.tombstone_key,
                pending.storage_key,
                src_dir_fd=root_fd,
                dst_dir_fd=root_fd,
                follow_symlinks=False,
            )
            os.unlink(pending.tombstone_key, dir_fd=root_fd)
            os.fsync(root_fd)
        except OSError:
            raise FileStorageError(
                "stored file could not be restored after deletion failure"
            ) from None
        finally:
            os.close(root_fd)

    def finish_delete(self, pending: PendingFileDeletion) -> None:
        """Permanently remove a tombstone after the database delete commits."""
        if pending.tombstone_key is None:
            return
        root_fd = self._open_root()
        try:
            os.unlink(pending.tombstone_key, dir_fd=root_fd)
            os.fsync(root_fd)
        except OSError:
            raise FileStorageError("deleted file could not be cleaned up") from None
        finally:
            os.close(root_fd)

    def _open_root(self) -> int:
        root_fd: int | None = None
        try:
            self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
            root_fd = os.open(
                self._root,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            )
            if not stat.S_ISDIR(os.fstat(root_fd).st_mode):
                raise FileStorageError("storage root is not a directory")
            os.fchmod(root_fd, 0o700)
            return root_fd
        except FileStorageError:
            if root_fd is not None:
                os.close(root_fd)
            raise
        except OSError:
            if root_fd is not None:
                os.close(root_fd)
            raise FileStorageError("private storage is unavailable") from None

    @staticmethod
    def _cleanup_upload(
        root_fd: int,
        temporary_name: str,
        temporary_exists: bool,
        published_key: str | None,
    ) -> None:
        try:
            if temporary_exists:
                try:
                    os.unlink(temporary_name, dir_fd=root_fd)
                except FileNotFoundError:
                    pass
            if published_key is not None:
                try:
                    os.unlink(published_key, dir_fd=root_fd)
                except FileNotFoundError:
                    pass
            os.fsync(root_fd)
        except OSError:
            raise FileStorageError("temporary upload data could not be cleaned up") from None


def _validate_upload_metadata(filename: str | None, content_type: str | None) -> None:
    if (
        not isinstance(filename, str)
        or not filename
        or len(filename) > 255
        or filename in {".", ".."}
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
        or any(ord(char) < 32 for char in filename)
    ):
        raise UploadRejectedError("invalid_filename", "A safe filename is required.", 422)
    if not filename.lower().endswith(".pdf"):
        raise UploadRejectedError("invalid_filename", "The filename must end in .pdf.", 415)
    media_type = (content_type or "").split(";", maxsplit=1)[0].strip().lower()
    if media_type != "application/pdf":
        raise UploadRejectedError(
            "unsupported_media_type",
            "Only application/pdf uploads are accepted.",
            415,
        )


def _validate_storage_key(storage_key: str) -> str:
    if not isinstance(storage_key, str) or not _STORAGE_KEY_RE.fullmatch(storage_key):
        raise FileStorageError("storage key is invalid")
    return storage_key
