"""Upload validation, local storage, and API workflow tests."""

import asyncio
import hashlib
import json
import sqlite3
import stat
from collections.abc import AsyncIterator
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.main import create_app
from app.storage.files import FileStorageError, LocalFileStorage, UploadRejectedError

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PDF_BYTES = b"%PDF-1.7\nminimal fixture\n%%EOF\n"


def _app(tmp_path: Path, *, max_size: int = 1024) -> tuple[FastAPI, Path, Path]:
    database_path = tmp_path / "texoryn.sqlite3"
    storage_path = tmp_path / "private-documents"
    migration_config = Config(str(PROJECT_ROOT / "alembic.ini"))
    migration_config.attributes["database_path"] = database_path
    command.upgrade(migration_config, "head")
    settings = Settings(
        environment="test",
        data_dir=tmp_path,
        document_storage_dir=storage_path,
        max_upload_size_bytes=max_size,
    )
    return create_app(settings), database_path, storage_path


def _request(
    app: FastAPI,
    method: str,
    path: str,
    **kwargs: object,
) -> tuple[int, dict[str, object]]:
    async def perform() -> tuple[int, dict[str, object]]:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://test",
            ) as client:
                response = await client.request(method, path, **kwargs)
                return response.status_code, response.json()

    return asyncio.run(perform())


def _upload(
    app: FastAPI,
    *,
    filename: str = "sample.pdf",
    contents: bytes = PDF_BYTES,
    content_type: str = "application/pdf",
) -> tuple[int, dict[str, object]]:
    return _request(
        app,
        "POST",
        "/api/v1/documents",
        files={"file": (filename, contents, content_type)},
    )


def test_storage_writes_private_generated_key_and_calculates_checksum(tmp_path: Path) -> None:
    root = tmp_path / "private"
    storage = LocalFileStorage(root)
    stored = storage.store_pdf(
        _bytes_io(PDF_BYTES),
        filename="client name.pdf",
        content_type="application/pdf",
        max_size_bytes=len(PDF_BYTES),
    )

    assert len(stored.storage_key) == 32
    assert stored.storage_key == stored.storage_key.lower()
    assert stored.file_size == len(PDF_BYTES)
    assert stored.sha256 == hashlib.sha256(PDF_BYTES).hexdigest()
    assert (root / stored.storage_key).read_bytes() == PDF_BYTES
    assert (root / stored.storage_key).parent.resolve() == root.resolve()
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / stored.storage_key).stat().st_mode) == 0o600


def test_storage_rejects_filename_path_control_and_mime_mismatches(tmp_path: Path) -> None:
    storage = LocalFileStorage(tmp_path / "private")
    for filename, media_type, expected_code in (
        ("../sample.pdf", "application/pdf", "invalid_filename"),
        ("sample.txt", "application/pdf", "invalid_filename"),
        ("sample", "application/pdf", "invalid_filename"),
        ("sample.pdf", "text/plain", "unsupported_media_type"),
        ("sample.pdf", None, "unsupported_media_type"),
    ):
        with pytest.raises(UploadRejectedError) as error:
            storage.store_pdf(
                _bytes_io(PDF_BYTES),
                filename=filename,
                content_type=media_type,
                max_size_bytes=100,
            )
        assert error.value.code == expected_code
    assert not (tmp_path / "private").exists()


@pytest.mark.parametrize(
    ("contents", "limit", "expected_code"),
    [
        (b"", 100, "empty_file"),
        (b"not a pdf", 100, "invalid_pdf"),
        (PDF_BYTES + b"x", len(PDF_BYTES), "upload_too_large"),
    ],
)
def test_storage_rejects_invalid_or_oversized_pdf_and_cleans_temporary_files(
    tmp_path: Path,
    contents: bytes,
    limit: int,
    expected_code: str,
) -> None:
    root = tmp_path / "private"
    with pytest.raises(UploadRejectedError) as error:
        LocalFileStorage(root).store_pdf(
            _bytes_io(contents),
            filename="sample.pdf",
            content_type="application/pdf",
            max_size_bytes=limit,
        )
    assert error.value.code == expected_code
    assert list(root.iterdir()) == []


def test_storage_cleans_temporary_file_after_cancellation(tmp_path: Path) -> None:
    class UploadCancelled(BaseException):
        pass

    class CancelAfterFirstRead(BytesIO):
        calls = 0

        def read(self, size: int = -1) -> bytes:
            self.calls += 1
            if self.calls == 2:
                raise UploadCancelled
            return super().read(size)

    root = tmp_path / "private"
    with pytest.raises(UploadCancelled):
        LocalFileStorage(root).store_pdf(
            CancelAfterFirstRead(PDF_BYTES * 5000),
            filename="sample.pdf",
            content_type="application/pdf",
            max_size_bytes=100_000_000,
        )
    assert list(root.iterdir()) == []


def test_storage_does_not_overwrite_existing_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    storage_key = uuid4().hex
    existing = root / storage_key
    existing.write_bytes(b"existing")
    monkeypatch.setattr("app.storage.files.uuid4", lambda: SimpleNamespace(hex=storage_key))

    with pytest.raises(FileStorageError):
        LocalFileStorage(root).store_pdf(
            _bytes_io(PDF_BYTES),
            filename="sample.pdf",
            content_type="application/pdf",
            max_size_bytes=100,
        )
    assert existing.read_bytes() == b"existing"
    assert sorted(path.name for path in root.iterdir()) == [storage_key]


def test_storage_rejects_symlinked_root_and_symlinked_storage_file(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    external_file = outside / "external"
    external_file.write_bytes(b"do not remove")
    root_link = tmp_path / "linked-root"
    root_link.symlink_to(outside, target_is_directory=True)

    with pytest.raises(FileStorageError):
        LocalFileStorage(root_link).store_pdf(
            _bytes_io(PDF_BYTES),
            filename="sample.pdf",
            content_type="application/pdf",
            max_size_bytes=100,
        )

    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    key = uuid4().hex
    (root / key).symlink_to(external_file)
    with pytest.raises(FileStorageError):
        LocalFileStorage(root).remove(key)
    assert external_file.read_bytes() == b"do not remove"


def test_successful_upload_returns_only_document_metadata_and_supports_get_list_delete(
    tmp_path: Path,
) -> None:
    app, database_path, storage_path = _app(tmp_path, max_size=len(PDF_BYTES))
    status, created = _upload(app)

    assert status == 201
    data = created["data"]
    assert isinstance(data, dict)
    assert data["status"] == "uploaded"
    assert data["file_size"] == len(PDF_BYTES)
    assert data["sha256"] == hashlib.sha256(PDF_BYTES).hexdigest()
    assert data["original_filename"] == "sample.pdf"
    assert not {"storage_key", "path", "storage_path"} & data.keys()
    document_id = data["id"]
    stored_files = [path for path in storage_path.iterdir() if not path.name.startswith(".")]
    assert len(stored_files) == 1
    assert stored_files[0].read_bytes() == PDF_BYTES
    assert stat.S_IMODE(stored_files[0].stat().st_mode) == 0o600

    status, detail = _request(app, "GET", f"/api/v1/documents/{document_id}")
    assert status == 200
    assert detail["data"] == data

    status, listing = _request(app, "GET", "/api/v1/documents?limit=1&offset=0")
    assert status == 200
    assert listing["data"]["documents"] == [data]  # type: ignore[index]
    assert listing["data"]["limit"] == 1  # type: ignore[index]

    status, deleted = _request(app, "DELETE", f"/api/v1/documents/{document_id}")
    assert status == 200
    assert deleted["data"] == {"id": document_id}
    assert list(storage_path.iterdir()) == []
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("SELECT count(*) FROM documents").fetchone() == (0,)


def test_invalid_uploads_have_structured_errors_and_leave_no_files(tmp_path: Path) -> None:
    app, _database_path, storage_path = _app(tmp_path, max_size=100)
    for filename, contents, media_type, expected_status, expected_code in (
        ("empty.pdf", b"", "application/pdf", 422, "empty_file"),
        ("wrong.txt", PDF_BYTES, "application/pdf", 415, "invalid_filename"),
        ("bad.pdf", b"not a PDF", "application/pdf", 422, "invalid_pdf"),
        ("mime.pdf", PDF_BYTES, "text/plain", 415, "unsupported_media_type"),
    ):
        status, response = _upload(
            app,
            filename=filename,
            contents=contents,
            content_type=media_type,
        )
        assert status == expected_status
        assert response["status"] == "error"
        assert response["error"]["code"] == expected_code  # type: ignore[index]
    assert list(storage_path.iterdir()) == []


def test_multiple_uploaded_files_are_rejected(tmp_path: Path) -> None:
    app, database_path, storage_path = _app(tmp_path)
    status, response = _request(
        app,
        "POST",
        "/api/v1/documents",
        files=[
            ("file", ("one.pdf", PDF_BYTES, "application/pdf")),
            ("file", ("two.pdf", PDF_BYTES, "application/pdf")),
        ],
    )
    assert status == 422
    assert response["error"]["code"] == "invalid_file_count"  # type: ignore[index]
    assert not storage_path.exists() or list(storage_path.iterdir()) == []
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("SELECT count(*) FROM documents").fetchone() == (0,)


def test_exact_limit_is_accepted_and_oversize_stream_without_content_length_is_rejected(
    tmp_path: Path,
) -> None:
    app, _database_path, storage_path = _app(tmp_path, max_size=len(PDF_BYTES))
    status, response = _upload(app, contents=PDF_BYTES)
    assert status == 201
    document_id = response["data"]["id"]  # type: ignore[index]

    boundary = "texoryn-boundary"
    body = (
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="too-large.pdf"\r\n'
            "Content-Type: application/pdf\r\n\r\n"
        ).encode()
        + PDF_BYTES
        + b"x\r\n"
        + f"--{boundary}--\r\n".encode()
    )

    async def streamed_body() -> AsyncIterator[bytes]:
        yield body[:40]
        yield body[40:]

    async def request_without_length() -> tuple[int, dict[str, object]]:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://test",
            ) as client:
                response = await client.post(
                    "/api/v1/documents",
                    content=streamed_body(),
                    headers={"content-type": f"multipart/form-data; boundary={boundary}"},
                )
                return response.status_code, response.json()

    status, rejected = asyncio.run(request_without_length())
    assert status == 413
    assert rejected["error"]["code"] == "upload_too_large"  # type: ignore[index]
    assert _request(app, "GET", f"/api/v1/documents/{document_id}")[0] == 200
    assert len([path for path in storage_path.iterdir() if not path.name.startswith(".")]) == 1


def test_database_failure_removes_published_file_and_storage_failure_creates_no_record(
    tmp_path: Path,
) -> None:
    app, database_path, storage_path = _app(tmp_path / "db-failure")
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "CREATE TRIGGER reject_document_insert BEFORE INSERT ON documents "
            "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )
    status, response = _upload(app)
    assert status == 500
    assert response["error"]["code"] == "document_create_failed"  # type: ignore[index]
    assert list(storage_path.iterdir()) == []
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("SELECT count(*) FROM documents").fetchone() == (0,)

    other_app, other_database, blocked_storage = _app(tmp_path / "storage-failure")
    blocked_storage.parent.mkdir(parents=True, exist_ok=True)
    blocked_storage.write_text("not a directory", encoding="utf-8")
    status, _response = _upload(other_app)
    assert status == 500
    with sqlite3.connect(other_database) as connection:
        assert connection.execute("SELECT count(*) FROM documents").fetchone() == (0,)


def test_identical_uploads_are_not_globally_deduplicated(tmp_path: Path) -> None:
    app, database_path, _storage_path = _app(tmp_path)
    first_status, first = _upload(app)
    second_status, second = _upload(app)
    assert first_status == second_status == 201
    assert first["data"]["id"] != second["data"]["id"]  # type: ignore[index]
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("SELECT count(DISTINCT sha256) FROM documents").fetchone() == (1,)
        assert connection.execute("SELECT count(*) FROM documents").fetchone() == (2,)


def test_document_listing_paginates_and_detail_not_found_returns_404(tmp_path: Path) -> None:
    app, _database_path, _storage_path = _app(tmp_path)
    first_status, first = _upload(app, filename="first.pdf")
    second_status, second = _upload(app, filename="second.pdf")
    assert first_status == second_status == 201

    status, first_page = _request(app, "GET", "/api/v1/documents?limit=1&offset=0")
    status2, second_page = _request(app, "GET", "/api/v1/documents?limit=1&offset=1")
    assert status == status2 == 200
    first_items = first_page["data"]["documents"]  # type: ignore[index]
    second_items = second_page["data"]["documents"]  # type: ignore[index]
    assert len(first_items) == len(second_items) == 1
    assert first_items[0]["id"] != second_items[0]["id"]
    assert {first_items[0]["id"], second_items[0]["id"]} == {
        first["data"]["id"],  # type: ignore[index]
        second["data"]["id"],  # type: ignore[index]
    }

    status, missing = _request(app, "GET", f"/api/v1/documents/{uuid4().hex}")
    assert status == 404
    assert missing["error"]["code"] == "not_found"  # type: ignore[index]


def test_delete_with_missing_file_succeeds_and_database_failure_restores_file(
    tmp_path: Path,
) -> None:
    app, database_path, storage_path = _app(tmp_path)
    status, created = _upload(app)
    document_id = created["data"]["id"]  # type: ignore[index]
    with sqlite3.connect(database_path) as connection:
        storage_key = connection.execute(
            "SELECT storage_key FROM documents WHERE id = ?", (document_id.replace("-", ""),)
        ).fetchone()[0]
    (storage_path / storage_key).unlink()
    status, _deleted = _request(app, "DELETE", f"/api/v1/documents/{document_id}")
    assert status == 200

    second_status, second = _upload(app)
    assert second_status == 201
    second_id = second["data"]["id"]  # type: ignore[index]
    with sqlite3.connect(database_path) as connection:
        second_key = connection.execute(
            "SELECT storage_key FROM documents WHERE id = ?", (second_id.replace("-", ""),)
        ).fetchone()[0]
        connection.execute(
            "CREATE TRIGGER reject_document_delete BEFORE DELETE ON documents "
            "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )
    second_file = storage_path / second_key
    assert second_file.is_file()
    status, rejected = _request(app, "DELETE", f"/api/v1/documents/{second_id}")
    assert status == 500
    assert rejected["error"]["code"] == "document_delete_failed"  # type: ignore[index]
    assert second_file.read_bytes() == PDF_BYTES
    assert _request(app, "GET", f"/api/v1/documents/{second_id}")[0] == 200


def test_upload_response_never_contains_internal_storage_details(tmp_path: Path) -> None:
    app, _database_path, storage_path = _app(tmp_path)
    status, response = _upload(app)
    assert status == 201
    serialized = json.dumps(response)
    assert "storage_key" not in serialized
    assert str(storage_path) not in serialized


def _bytes_io(contents: bytes):
    return BytesIO(contents)
