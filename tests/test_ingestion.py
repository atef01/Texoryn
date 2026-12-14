"""Durable processing queue, worker, and upload-to-extraction tests."""

import asyncio
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.composition import create_worker_runtime
from app.core.config import Settings
from app.infrastructure.database import create_database_engine, create_session_factory
from app.ingestion.queue import ProcessingQueue, ProcessingQueueError
from app.ingestion.worker import DocumentWorker
from app.main import create_app
from app.parsers.models import ExtractedPage
from app.parsers.rust import RustParserAdapter
from app.storage.documents import DocumentService
from app.storage.files import FileStorageError, LocalFileStorage
from app.storage.models import Document, DocumentPage, ProcessingJob

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PDF_BYTES = b"%PDF-1.7\nfake fixture\n%%EOF\n"


@pytest.fixture
def database(
    tmp_path: Path,
) -> tuple[Engine, sessionmaker[Session], DocumentService, ProcessingQueue]:
    path = tmp_path / "texoryn.sqlite3"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_path"] = path
    command.upgrade(config, "head")
    engine = create_database_engine(path)
    sessions = create_session_factory(engine)
    yield engine, sessions, DocumentService(sessions), ProcessingQueue(sessions)
    engine.dispose()


def _create_document(service: DocumentService, filename: str = "sample.pdf") -> str:
    return service.create_document(
        original_filename=filename,
        content_type="application/pdf",
        file_size=len(PDF_BYTES),
        sha256="a" * 64,
    ).id


def _pages(*texts: str) -> tuple[ExtractedPage, ...]:
    count = len(texts)
    return tuple(
        ExtractedPage(
            source_filename="sample.pdf",
            source_path="/internal/runtime/sample.pdf",
            page=number,
            page_count=count,
            language="auto",
            extractor="text_layer",
            ocr=False,
            ocr_confidence=None,
            text=text,
            text_norm=" ".join(part for line in text.split("\n") if (part := line.strip())),
        )
        for number, text in enumerate(texts, start=1)
    )


def test_queue_is_idempotent_tracks_attempts_and_caps_manual_retries(
    database: tuple[Engine, sessionmaker[Session], DocumentService, ProcessingQueue],
) -> None:
    _engine, _sessions, documents, queue = database
    document_id = _create_document(documents)

    queued = queue.enqueue(document_id, max_attempts=2)
    duplicate = queue.enqueue(document_id, max_attempts=2)
    assert queued.id == duplicate.id
    assert duplicate.status == "queued"
    assert duplicate.attempt_count == 0

    first = queue.claim_next(worker_id="a" * 32, max_attempts=2, lease_seconds=30)
    assert first is not None
    assert first.attempt_count == 1
    assert queue.enqueue(document_id, max_attempts=2).status == "processing"
    queue.fail(first.id, worker_id=first.worker_id, error_code="parser_timeout")

    retry = queue.enqueue(document_id, max_attempts=2)
    assert retry.status == "queued"
    assert retry.attempt_count == 1
    second = queue.claim_next(worker_id="b" * 32, max_attempts=2, lease_seconds=30)
    assert second is not None
    queue.fail(second.id, worker_id=second.worker_id, error_code="parser_timeout")

    with pytest.raises(ProcessingQueueError, match="maximum processing attempts"):
        queue.enqueue(document_id, max_attempts=2)
    assert documents.get_document(document_id).status == "failed"


def test_only_one_concurrent_worker_claims_a_job(
    database: tuple[Engine, sessionmaker[Session], DocumentService, ProcessingQueue],
) -> None:
    _engine, _sessions, documents, queue = database
    document_id = _create_document(documents)
    queue.enqueue(document_id, max_attempts=3)

    def claim(worker: str):
        return queue.claim_next(worker_id=worker * 32, max_attempts=3, lease_seconds=30)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, ("a", "b")))

    claims = [job for job in results if job is not None]
    assert len(claims) == 1
    assert claims[0].attempt_count == 1
    assert documents.get_document(document_id).status == "processing"


def test_expired_lease_is_reclaimed_and_exhaustion_fails_document(
    database: tuple[Engine, sessionmaker[Session], DocumentService, ProcessingQueue],
) -> None:
    _engine, sessions, documents, queue = database
    document_id = _create_document(documents)
    queue.enqueue(document_id, max_attempts=2)
    first = queue.claim_next(worker_id="a" * 32, max_attempts=2, lease_seconds=30)
    assert first is not None
    with sessions.begin() as session:
        job = session.get(ProcessingJob, first.id)
        job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)

    second = queue.claim_next(worker_id="b" * 32, max_attempts=2, lease_seconds=30)
    assert second is not None
    assert second.attempt_count == 2
    with pytest.raises(ProcessingQueueError, match="no longer owns"):
        queue.complete(first.id, worker_id=first.worker_id, pages=_pages("stale worker"))

    with sessions.begin() as session:
        job = session.get(ProcessingJob, second.id)
        job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert queue.claim_next(worker_id="c" * 32, max_attempts=2, lease_seconds=30) is None
    assert documents.get_document(document_id).status == "failed"
    assert queue.get_for_document(document_id).error_code == "worker_interrupted"


def test_completion_is_atomic_preserves_empty_pages_and_blocks_implicit_reprocessing(
    database: tuple[Engine, sessionmaker[Session], DocumentService, ProcessingQueue],
) -> None:
    _engine, sessions, documents, queue = database
    document_id = _create_document(documents)
    queue.enqueue(document_id, max_attempts=3)
    claim = queue.claim_next(worker_id="d" * 32, max_attempts=3, lease_seconds=30)
    assert claim is not None
    queue.complete(claim.id, worker_id=claim.worker_id, pages=_pages("text", ""))

    assert documents.get_document(document_id).status == "completed"
    assert [page.text for page in documents.get_pages(document_id)] == ["text", ""]
    job = queue.get_for_document(document_id)
    assert job is not None and job.status == "completed"
    with pytest.raises(ProcessingQueueError, match="already completed"):
        queue.enqueue(document_id, max_attempts=3)

    with sessions() as session:
        assert (
            session.scalar(select(DocumentPage.id).where(DocumentPage.document_id == document_id))
            is not None
        )


def test_failed_replacement_rolls_back_old_pages_and_marks_job_failed(
    database: tuple[Engine, sessionmaker[Session], DocumentService, ProcessingQueue],
) -> None:
    engine, _sessions, documents, queue = database
    document_id = _create_document(documents)
    queue.enqueue(document_id, max_attempts=3)
    first = queue.claim_next(worker_id="e" * 32, max_attempts=3, lease_seconds=30)
    assert first is not None
    queue.complete(first.id, worker_id=first.worker_id, pages=_pages("old result"))

    with _sessions.begin() as session:
        document = session.get(Document, document_id)
        job = session.scalar(select(ProcessingJob).where(ProcessingJob.document_id == document_id))
        document.status = "queued"
        document.error_code = None
        job.status = "queued"
        job.error_code = None
        job.completed_at = None
    second = queue.claim_next(worker_id="f" * 32, max_attempts=3, lease_seconds=30)
    assert second is not None
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER reject_ingestion_page BEFORE UPDATE ON document_pages "
            "BEGIN SELECT RAISE(ABORT, 'simulated persistence failure'); END"
        )

    with pytest.raises(IntegrityError):
        queue.complete(second.id, worker_id=second.worker_id, pages=_pages("new result"))
    queue.fail(
        second.id,
        worker_id=second.worker_id,
        error_code="processing_persistence_failed",
    )
    assert documents.get_document(document_id).status == "failed"
    assert [page.text for page in documents.get_pages(document_id)] == ["old result"]
    assert queue.get_for_document(document_id).status == "failed"
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TRIGGER reject_ingestion_page")


def test_worker_interruption_requeues_until_attempt_limit(
    database: tuple[Engine, sessionmaker[Session], DocumentService, ProcessingQueue],
) -> None:
    _engine, _sessions, documents, queue = database
    document_id = _create_document(documents)
    queue.enqueue(document_id, max_attempts=2)
    claim = queue.claim_next(worker_id="g" * 32, max_attempts=2, lease_seconds=30)
    assert claim is not None
    queue.interrupt(claim.id, worker_id=claim.worker_id, max_attempts=2)
    assert queue.get_for_document(document_id).status == "queued"
    assert documents.get_document(document_id).status == "queued"

    second = queue.claim_next(worker_id="h" * 32, max_attempts=2, lease_seconds=30)
    assert second is not None
    queue.interrupt(second.id, worker_id=second.worker_id, max_attempts=2)
    assert queue.get_for_document(document_id).error_code == "worker_interrupted"
    assert documents.get_document(document_id).status == "failed"


def test_worker_marks_missing_stored_pdf_as_failed(
    database: tuple[Engine, sessionmaker[Session], DocumentService, ProcessingQueue],
    tmp_path: Path,
) -> None:
    _engine, sessions, documents, queue = database
    document_id = _create_document(documents)
    queue.enqueue(document_id, max_attempts=2)
    settings = Settings(
        environment="test",
        data_dir=tmp_path,
        document_storage_dir=tmp_path / "private",
    )
    worker = DocumentWorker(
        settings,
        queue=queue,
        files=LocalFileStorage(settings.document_storage_dir),
        parser=RustParserAdapter(settings),
    )

    assert asyncio.run(worker.run_once())
    assert documents.get_document(document_id).status == "failed"
    assert documents.get_document(document_id).error_code == "stored_pdf_missing"
    assert queue.get_for_document(document_id).status == "failed"


def test_storage_resolves_only_regular_files_beneath_private_root(tmp_path: Path) -> None:
    root = tmp_path / "private"
    files = LocalFileStorage(root)
    stored = files.store_pdf(
        BytesIO(PDF_BYTES),
        filename="sample.pdf",
        content_type="application/pdf",
        max_size_bytes=len(PDF_BYTES),
    )
    path = files.resolve_for_read(stored.storage_key)
    assert path.parent == root.resolve()
    assert path.read_bytes() == PDF_BYTES

    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"not private")
    (root / stored.storage_key).unlink()
    (root / stored.storage_key).symlink_to(outside)
    with pytest.raises(FileStorageError):
        files.resolve_for_read(stored.storage_key)


def test_worker_run_stops_cleanly_when_shutdown_event_is_set(
    database: tuple[Engine, sessionmaker[Session], DocumentService, ProcessingQueue],
    tmp_path: Path,
) -> None:
    _engine, _sessions, _documents, queue = database
    settings = Settings(
        environment="test",
        data_dir=tmp_path,
        document_storage_dir=tmp_path / "private",
        worker_poll_interval_seconds=0.1,
    )
    worker = DocumentWorker(
        settings,
        queue=queue,
        files=LocalFileStorage(tmp_path / "private"),
        parser=RustParserAdapter(settings),
    )

    async def stop_worker() -> None:
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.01, stop.set)
        await worker.run(stop)

    asyncio.run(stop_worker())


def test_worker_cancellation_releases_lease_and_cleans_parser_workspace(
    database: tuple[Engine, sessionmaker[Session], DocumentService, ProcessingQueue],
    tmp_path: Path,
) -> None:
    _engine, sessions, documents, queue = database
    files = LocalFileStorage(tmp_path / "private")
    stored = files.store_pdf(
        BytesIO(PDF_BYTES),
        filename="sample.pdf",
        content_type="application/pdf",
        max_size_bytes=len(PDF_BYTES),
    )
    document = documents.create_document(
        original_filename="sample.pdf",
        content_type="application/pdf",
        file_size=stored.file_size,
        sha256=stored.sha256,
        storage_key=stored.storage_key,
    )
    queue.enqueue(document.id, max_attempts=2)

    executable = tmp_path / "slow parser"
    executable.write_text(
        f"#!{sys.executable}\nimport time\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    pdfium = tmp_path / "pdfium"
    pdfium.mkdir()
    (pdfium / "libpdfium.so").write_bytes(b"test placeholder")
    settings = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        document_storage_dir=tmp_path / "private",
        parser_executable=executable,
        pdfium_dir=pdfium,
        parser_timeout_seconds=10,
    )
    worker = DocumentWorker(
        settings,
        queue=queue,
        files=files,
        parser=RustParserAdapter(settings),
    )

    async def cancel_worker() -> None:
        task = asyncio.create_task(worker.run_once())
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_worker())
    assert documents.get_document(document.id).status == "queued"
    assert queue.get_for_document(document.id).attempt_count == 1
    assert not list(settings.data_dir.glob("texoryn-parser-*"))


def test_processing_job_migration_can_be_downgraded_and_reapplied(tmp_path: Path) -> None:
    path = tmp_path / "migration.sqlite3"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_path"] = path
    command.upgrade(config, "head")
    engine = create_database_engine(path)
    assert "processing_jobs" in set(inspect(engine).get_table_names())
    engine.dispose()

    command.downgrade(config, "3ee3d0d4b8dd")
    engine = create_database_engine(path)
    tables = set(inspect(engine).get_table_names())
    assert "processing_jobs" not in tables
    assert {"documents", "document_pages"} <= tables
    engine.dispose()

    command.upgrade(config, "head")
    engine = create_database_engine(path)
    assert "processing_jobs" in set(inspect(engine).get_table_names())
    engine.dispose()


def _fake_parser(tmp_path: Path, *, pages: tuple[str, ...] = ("extracted", "")) -> Path:
    executable = tmp_path / "fake parser with spaces"
    program = f"""
import json
import sys
from pathlib import Path
args = sys.argv[1:]
source = Path(args[0])
language = args[args.index("--lang") + 1]
records = []
texts = {pages!r}
for page, text in enumerate(texts, 1):
    normalized = " ".join(part for line in text.split("\\n") if (part := line.strip()))
    records.append({{
        "source_filename": source.name,
        "source_path": str(source),
        "page": page,
        "page_count": len(texts),
        "language": language,
        "extractor": "text_layer",
        "ocr": False,
        "ocr_confidence": None,
        "text": text,
        "text_norm": normalized,
    }})
Path(args[args.index("--out") + 1]).write_text(
    "".join(json.dumps(record) + "\\n" for record in records),
    encoding="utf-8",
)
"""
    executable.write_text(f"#!{sys.executable}\n{program}", encoding="utf-8")
    executable.chmod(0o755)
    return executable


def test_end_to_end_upload_enqueue_worker_and_metadata(tmp_path: Path) -> None:
    parser = _fake_parser(tmp_path)
    pdfium = tmp_path / "pdfium"
    pdfium.mkdir()
    (pdfium / "libpdfium.so").write_bytes(b"test placeholder")
    database_path = tmp_path / "data.sqlite3"
    storage_path = tmp_path / "private-documents"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_path"] = database_path
    command.upgrade(config, "head")
    settings = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_path=database_path,
        document_storage_dir=storage_path,
        parser_executable=parser,
        pdfium_dir=pdfium,
        parser_timeout_seconds=5,
    )
    application: FastAPI = create_app(settings)

    async def workflow() -> None:
        async with application.router.lifespan_context(application):
            async with AsyncClient(
                transport=ASGITransport(app=application),
                base_url="http://test",
            ) as client:
                uploaded = await client.post(
                    "/api/v1/documents",
                    files={"file": ("sample.pdf", PDF_BYTES, "application/pdf")},
                )
                assert uploaded.status_code == 201
                document_id = uploaded.json()["data"]["id"]

                queued = await client.post(f"/api/v1/documents/{document_id}/process")
                duplicate = await client.post(f"/api/v1/documents/{document_id}/process")
                assert queued.status_code == duplicate.status_code == 202
                assert queued.json()["data"]["id"] == duplicate.json()["data"]["id"]
                assert queued.json()["data"]["status"] == "queued"
                assert "lease" not in json.dumps(queued.json()).lower()
                assert str(tmp_path) not in json.dumps(queued.json())
                deletion = await client.delete(f"/api/v1/documents/{document_id}")
                assert deletion.status_code == 409
                stored_files = [
                    path for path in storage_path.iterdir() if not path.name.startswith(".")
                ]
                assert len(stored_files) == 1

                worker_runtime = create_worker_runtime(settings)
                try:
                    assert await worker_runtime.worker.run_once()
                finally:
                    worker_runtime.close()
                detail = await client.get(f"/api/v1/documents/{document_id}")
                assert detail.status_code == 200
                metadata = detail.json()["data"]
                assert metadata["status"] == "completed"
                assert metadata["page_count"] == 2
                assert metadata["processed_at"] is not None
                assert not {"storage_key", "path", "worker_id"} & metadata.keys()
                document_service = DocumentService(application.state.database_sessions)
                pages = document_service.get_pages(document_id)
                assert [page.text for page in pages] == ["extracted", ""]
                assert pages[1].page_number == 2

    asyncio.run(workflow())


def test_processing_api_not_found_and_completed_conflict(tmp_path: Path) -> None:
    database_path = tmp_path / "db.sqlite3"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_path"] = database_path
    command.upgrade(config, "head")
    app = create_app(
        Settings(
            environment="test",
            data_dir=tmp_path,
            database_path=database_path,
            document_storage_dir=tmp_path / "documents",
            worker_max_attempts=2,
        )
    )
    engine = create_database_engine(database_path)
    sessions = create_session_factory(engine)
    service = DocumentService(sessions)
    queue = ProcessingQueue(sessions)
    document_id = _create_document(service)
    service.transition_status(document_id, "processing")
    service.save_extracted_pages(document_id, _pages("done"))
    failed_id = _create_document(service, "retry.pdf")
    queue.enqueue(failed_id, max_attempts=2)
    failed_claim = queue.claim_next(
        worker_id="i" * 32,
        max_attempts=2,
        lease_seconds=30,
    )
    assert failed_claim is not None
    queue.fail(failed_claim.id, worker_id=failed_claim.worker_id, error_code="parser_timeout")

    exhausted_id = _create_document(service, "exhausted.pdf")
    queue.enqueue(exhausted_id, max_attempts=2)
    for worker_id in ("j", "k"):
        claim = queue.claim_next(
            worker_id=worker_id * 32,
            max_attempts=2,
            lease_seconds=30,
        )
        assert claim is not None
        queue.fail(claim.id, worker_id=claim.worker_id, error_code="parser_timeout")
        if worker_id == "j":
            queue.enqueue(exhausted_id, max_attempts=2)
    engine.dispose()

    async def request() -> None:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                missing = await client.post(f"/api/v1/documents/{uuid4().hex}/process")
                completed = await client.post(f"/api/v1/documents/{document_id}/process")
                retried = await client.post(f"/api/v1/documents/{failed_id}/process")
                exhausted = await client.post(f"/api/v1/documents/{exhausted_id}/process")
                assert missing.status_code == 404
                assert completed.status_code == 409
                assert completed.json()["error"]["code"] == "document_already_completed"
                assert retried.status_code == 202
                assert retried.json()["data"]["status"] == "queued"
                assert retried.json()["data"]["attempt_count"] == 1
                assert exhausted.status_code == 409
                assert exhausted.json()["error"]["code"] == "retry_exhausted"
                assert str(tmp_path) not in json.dumps(completed.json())

    asyncio.run(request())
