"""Real PostgreSQL integration coverage for migrations, persistence, search, and jobs."""

import asyncio
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from app.composition import create_api_runtime, create_worker_runtime
from app.core.config import Settings
from app.infrastructure.database import PostgreSQLDatabase
from app.ingestion.contracts import ProcessingQueueError
from app.ingestion.queue import ProcessingQueue
from app.parsers.models import ExtractedPage
from app.persistence.contracts import DocumentStatus
from app.search.contracts import SearchQueryError
from app.search.postgresql import PostgreSQLSearchService
from app.storage.documents import DocumentService, persist_extracted_pages
from app.storage.models import Document, DocumentPage, ProcessingJob

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_TEST_URL = os.environ.get("TEXORYN_A10_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not _TEST_URL,
    reason="set TEXORYN_A10_TEST_DATABASE_URL to an isolated PostgreSQL test database",
)


@pytest.fixture
def postgres_runtime(tmp_path: Path):
    if not _TEST_URL:
        pytest.skip("PostgreSQL test URL is unavailable")

    base_url = make_url(_TEST_URL)
    if base_url.get_backend_name() != "postgresql":
        pytest.fail("TEXORYN_A10_TEST_DATABASE_URL must use PostgreSQL")
    base_url = base_url.set(drivername="postgresql+psycopg")
    admin_engine = create_engine(
        base_url,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 10},
    )
    schema = f"texoryn_test_{uuid4().hex}"
    scoped_url = base_url.set(query={**base_url.query, "options": f"-csearch_path={schema}"})
    database: PostgreSQLDatabase | None = None
    schema_created = False
    try:
        with admin_engine.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        schema_created = True
        settings = Settings(
            environment="test",
            data_dir=tmp_path / "data",
            database_provider="postgresql",
            database_url=scoped_url.render_as_string(hide_password=False),
            search_provider="postgresql_fts",
        )
        migration_config = Config(str(PROJECT_ROOT / "alembic.ini"))
        migration_config.attributes["database_url"] = scoped_url
        command.upgrade(migration_config, "head")
        database = PostgreSQLDatabase(settings)
        database.check_connection()
        documents = DocumentService(database.sessions)
        search = PostgreSQLSearchService(database.sessions)
        queue = ProcessingQueue(database.sessions)
        yield settings, database, documents, search, queue, migration_config
    finally:
        if database is not None:
            database.close()
        if schema_created:
            with admin_engine.begin() as connection:
                connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin_engine.dispose()


def _pages(*values: tuple[str, str]) -> tuple[ExtractedPage, ...]:
    page_count = len(values)
    return tuple(
        ExtractedPage(
            source_filename="source.pdf",
            source_path="/private/source.pdf",
            page=number,
            page_count=page_count,
            language=language,
            extractor="text_layer",
            ocr=False,
            ocr_confidence=None,
            text=page_text,
            text_norm=" ".join(part for line in page_text.split("\n") if (part := line.strip())),
        )
        for number, (page_text, language) in enumerate(values, start=1)
    )


def _create_document(
    documents: DocumentService,
    *pages: tuple[str, str],
    filename: str = "sample.pdf",
) -> str:
    record = documents.create_document(
        original_filename=filename,
        content_type="application/pdf",
        file_size=100,
        sha256=hashlib.sha256(uuid4().bytes).hexdigest(),
    )
    documents.transition_status(record.id, DocumentStatus.PROCESSING)
    documents.save_extracted_pages(record.id, _pages(*pages))
    return record.id


def test_postgresql_migrations_schema_and_document_integrity(postgres_runtime) -> None:
    _settings, database, documents, _search, queue, migration_config = postgres_runtime
    assert database.check_application_schema()
    with database.engine.connect() as connection:
        assert connection.exec_driver_sql("SHOW server_version_num").scalar_one()
        indexes = {index["name"] for index in inspect(connection).get_indexes("document_pages")}
        assert "ix_document_pages_search_vector" in indexes

    document_id = _create_document(documents, ("persisted page", "en"))
    page = documents.get_pages(document_id)[0]
    with pytest.raises(IntegrityError):
        with database.sessions.begin() as session:
            duplicate = DocumentPage(
                id=uuid4().hex,
                document_id=document_id,
                page_number=page.page_number,
                text="duplicate page",
                text_norm="duplicate page",
                language="en",
                extractor="text_layer",
            )
            session.add(duplicate)
            session.flush()

    documents.delete_document(document_id)
    with database.sessions() as session:
        assert (
            session.scalar(select(DocumentPage.id).where(DocumentPage.document_id == document_id))
            is None
        )

    queued_id = documents.create_document(
        original_filename="queued.pdf",
        content_type="application/pdf",
        file_size=100,
        sha256=hashlib.sha256(b"queued").hexdigest(),
    ).id
    queue.enqueue(queued_id, max_attempts=3)
    with database.sessions.begin() as session:
        session.delete(session.get(Document, queued_id))
    with database.sessions() as session:
        assert (
            session.scalar(select(ProcessingJob.id).where(ProcessingJob.document_id == queued_id))
            is None
        )

    command.downgrade(migration_config, "base")
    assert not database.check_application_schema()
    command.upgrade(migration_config, "head")
    assert database.check_application_schema()


def test_postgresql_search_language_filtering_ranking_and_index_updates(postgres_runtime) -> None:
    _settings, database, documents, search, _queue, _config = postgres_runtime
    assert search.capabilities.provider == "postgresql_fts"
    assert search.capabilities.ranking_method == "ts_rank_cd"
    assert search.capabilities.ranking_higher_is_better
    assert not search.capabilities.supports_prefix_queries
    first_id = _create_document(
        documents,
        ("quick brown fox shares ranking words", "en"),
        filename="first.pdf",
    )
    second_id = _create_document(
        documents,
        ("quick brown fox shares ranking words", "en"),
        filename="second.pdf",
    )
    _create_document(
        documents,
        ("français et élégant texte", "fr"),
        filename="french.pdf",
    )
    _create_document(
        documents,
        ("مرحبا بالعالم", "ar"),
        filename="arabic.pdf",
    )
    assert search.check_available()
    assert search.search('"quick brown"').total == 2
    assert search.search("quick AND fox").total == 2
    assert search.search("fox OR rabbit").total == 2
    assert search.search("français").total == 1
    assert search.search("مرحبا").total == 1
    assert search.search("ranking", document_id=first_id).total == 1
    assert search.search("ranking", document_id=uuid4().hex).total == 0
    with pytest.raises(SearchQueryError, match="prefix"):
        search.search("rank*")

    first_page = search.search("shares", page=1, page_size=1)
    second_page = search.search("shares", page=2, page_size=1)
    assert first_page.total == 2
    assert first_page.results[0].ranking is not None
    assert first_page.results[0].ranking.method == "ts_rank_cd"
    assert first_page.results[0].ranking.higher_is_better
    assert first_page.results[0].document_id != second_page.results[0].document_id
    assert (first_page.results[0].document_id, second_page.results[0].document_id) == tuple(
        sorted((first_id, second_id))
    )
    assert first_page.results[0].score >= second_page.results[0].score

    with database.sessions.begin() as session:
        page = session.scalar(
            select(DocumentPage).where(
                DocumentPage.document_id == first_id,
                DocumentPage.page_number == 1,
            )
        )
        page.text = "replacement searchable content"
        page.text_norm = "replacement searchable content"
    assert search.search("ranking").total == 1
    assert search.search("replacement").total == 1

    hidden_id = documents.create_document(
        original_filename="in-progress.pdf",
        content_type="application/pdf",
        file_size=100,
        sha256=hashlib.sha256(b"in-progress").hexdigest(),
    ).id
    with database.sessions.begin() as session:
        session.add(
            DocumentPage(
                id=uuid4().hex,
                document_id=hidden_id,
                page_number=1,
                text="hidden in progress token",
                text_norm="hidden in progress token",
                language="en",
                extractor="text_layer",
            )
        )
        session.flush()
    assert search.search("hidden").total == 0

    _create_document(
        documents,
        ('before <script>alert("x")</script> markedword after', "en"),
        filename="snippet.pdf",
    )
    snippet = search.search("markedword").results[0].snippet
    assert "<script>" not in snippet
    assert "<mark>markedword</mark>" in snippet
    assert "<" not in snippet.replace("<mark>", "").replace("</mark>", "")

    documents.delete_document(first_id)
    assert search.search("replacement").total == 0


def test_postgresql_failed_page_replacement_rolls_back_old_content(postgres_runtime) -> None:
    _settings, database, documents, search, _queue, _config = postgres_runtime
    document_id = _create_document(documents, ("previous committed phrase", "en"))
    with database.engine.begin() as connection:
        connection.exec_driver_sql(
            "ALTER TABLE document_pages ADD CONSTRAINT "
            "ck_test_reject_replacement CHECK (text <> 'reject replacement')"
        )

    with pytest.raises(IntegrityError):
        with database.sessions.begin() as session:
            document = session.get(Document, document_id)
            document.status = DocumentStatus.PROCESSING
            persist_extracted_pages(
                session,
                document_id,
                _pages(("reject replacement", "en")),
            )

    assert documents.get_document(document_id).status == DocumentStatus.COMPLETED
    assert documents.get_pages(document_id)[0].text == "previous committed phrase"
    assert search.search('"previous committed"').total == 1
    assert search.search("reject").total == 0


def test_postgresql_workers_claim_unique_jobs_and_recover_expired_lease(postgres_runtime) -> None:
    _settings, database, documents, _search, queue, _config = postgres_runtime
    document_ids = [
        documents.create_document(
            original_filename=f"job-{index}.pdf",
            content_type="application/pdf",
            file_size=100,
            sha256=hashlib.sha256(f"job-{index}".encode()).hexdigest(),
        ).id
        for index in range(8)
    ]
    for document_id in document_ids:
        queue.enqueue(document_id, max_attempts=3)

    def claim(worker_number: int):
        return queue.claim_next(
            worker_id=f"worker-{worker_number}",
            max_attempts=3,
            lease_seconds=30,
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        claims = list(executor.map(claim, range(8)))
    claimed_ids = [item.document_id for item in claims if item is not None]
    assert len(claimed_ids) == 8
    assert len(set(claimed_ids)) == 8

    retry_document = documents.create_document(
        original_filename="stale.pdf",
        content_type="application/pdf",
        file_size=100,
        sha256=hashlib.sha256(b"stale").hexdigest(),
    ).id
    queue.enqueue(retry_document, max_attempts=3)
    first_claim = queue.claim_next(
        worker_id="worker-stale",
        max_attempts=3,
        lease_seconds=1,
    )
    with database.sessions.begin() as session:
        job = session.scalar(
            select(ProcessingJob).where(ProcessingJob.document_id == retry_document)
        )
        job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)

    recovered = queue.claim_next(
        worker_id="worker-recovery",
        max_attempts=3,
        lease_seconds=30,
    )
    assert first_claim is not None
    assert recovered is not None
    assert recovered.document_id == retry_document
    assert recovered.attempt_count == 2
    queue.fail(recovered.id, worker_id="worker-recovery", error_code="parser_failed")
    queue.enqueue(retry_document, max_attempts=3)
    final_attempt = queue.claim_next(
        worker_id="worker-final",
        max_attempts=3,
        lease_seconds=30,
    )
    assert final_attempt is not None
    assert final_attempt.document_id == retry_document
    assert final_attempt.attempt_count == 3
    queue.fail(final_attempt.id, worker_id="worker-final", error_code="parser_failed")
    with pytest.raises(ProcessingQueueError, match="maximum processing attempts"):
        queue.enqueue(retry_document, max_attempts=3)


def test_postgresql_api_and_worker_composition_share_selected_providers(
    postgres_runtime,
    tmp_path: Path,
) -> None:
    settings, _database, documents, _search, _queue, _config = postgres_runtime
    _create_document(documents, ("orchestrated PostgreSQL phrase", "en"))
    parser = tmp_path / "parser"
    parser.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    parser.chmod(0o755)
    pdfium = tmp_path / "pdfium"
    pdfium.mkdir()
    (pdfium / "libpdfium.so").write_bytes(b"fixture")
    settings.parser_executable = parser
    settings.pdfium_dir = pdfium

    async def create_and_close_api():
        runtime = await create_api_runtime(settings)
        try:
            return (
                runtime.database,
                runtime.search_service,
                await runtime.system_status.discover_capabilities(),
            )
        finally:
            await runtime.close()

    api_database, api_search, capabilities = asyncio.run(create_and_close_api())
    assert isinstance(api_database, PostgreSQLDatabase)
    assert api_search.capabilities.provider == "postgresql_fts"
    assert capabilities["providers"]["database"]["provider"] == "postgresql"
    assert capabilities["providers"]["search"]["provider"] == "postgresql_fts"

    from app.main import create_app

    application = create_app(settings)

    async def search_through_api():
        async with application.router.lifespan_context(application):
            async with AsyncClient(
                transport=ASGITransport(app=application),
                base_url="http://test",
            ) as client:
                return await client.get(
                    "/api/v1/search",
                    params={"q": '"orchestrated PostgreSQL"', "page_size": 1},
                )

    response = asyncio.run(search_through_api())
    assert response.status_code == 200
    assert response.json()["data"]["total"] == 1
    assert response.json()["data"]["results"][0]["original_filename"] == "sample.pdf"

    worker = create_worker_runtime(settings)
    try:
        assert isinstance(worker.database, PostgreSQLDatabase)
    finally:
        worker.close()
