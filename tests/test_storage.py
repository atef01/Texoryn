"""Database migration and document persistence tests."""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.infrastructure.database import create_database_engine, create_session_factory
from app.main import create_app
from app.parsers.models import ExtractedPage
from app.persistence.contracts import PersistenceError
from app.storage.documents import (
    DocumentNotFoundError,
    DocumentService,
    DocumentServiceError,
    DocumentStatus,
    InvalidStatusTransitionError,
)
from app.storage.models import DocumentPage

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def database(tmp_path: Path) -> Iterator[tuple[Engine, sessionmaker[Session]]]:
    database_path = tmp_path / "db" / "test.sqlite3"
    migration_config = Config(str(PROJECT_ROOT / "alembic.ini"))
    migration_config.attributes["database_path"] = database_path
    command.upgrade(migration_config, "head")
    engine = create_database_engine(database_path)
    yield engine, create_session_factory(engine)
    engine.dispose()


def _service(database: tuple[Engine, sessionmaker[Session]]) -> DocumentService:
    return DocumentService(database[1])


def _create_document(
    service: DocumentService,
    *,
    filename: str = "sample.pdf",
    checksum: str = "a" * 64,
) -> str:
    return service.create_document(
        original_filename=filename,
        content_type="application/pdf",
        file_size=100,
        sha256=checksum,
    ).id


def _pages(*texts: str) -> tuple[ExtractedPage, ...]:
    count = len(texts)
    return tuple(
        ExtractedPage(
            source_filename="source.pdf",
            source_path="/untrusted/runtime/source.pdf",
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


def _complete_document(service: DocumentService, *texts: str) -> str:
    document_id = _create_document(service)
    service.transition_status(document_id, DocumentStatus.PROCESSING)
    service.save_extracted_pages(document_id, _pages(*texts))
    return document_id


def test_engine_connection_does_not_create_schema(tmp_path: Path) -> None:
    engine = create_database_engine(tmp_path / "data" / "app.sqlite3")
    try:
        with engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT 1").scalar_one() == 1
        assert inspect(engine).get_table_names() == []
    finally:
        engine.dispose()


def test_application_lifespan_opens_and_disposes_database(tmp_path: Path) -> None:
    settings = Settings(environment="test", data_dir=tmp_path)
    application = create_app(settings)

    async def run_lifespan() -> None:
        async with application.router.lifespan_context(application):
            engine = application.state.database_engine
            assert application.state.database_sessions is not None
            assert inspect(engine).get_table_names() == []

    asyncio.run(run_lifespan())
    assert settings.database_path is not None and settings.database_path.is_file()


def test_migration_upgrade_and_downgrade(tmp_path: Path) -> None:
    database_path = tmp_path / "migration.sqlite3"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_path"] = database_path

    command.upgrade(config, "head")
    engine = create_database_engine(database_path)
    assert {"documents", "document_pages", "document_pages_fts"} <= set(
        inspect(engine).get_table_names()
    )
    engine.dispose()

    command.downgrade(config, "base")
    engine = create_database_engine(database_path)
    assert "documents" not in inspect(engine).get_table_names()
    assert "document_pages" not in inspect(engine).get_table_names()
    assert "document_pages_fts" not in inspect(engine).get_table_names()
    engine.dispose()

    command.upgrade(config, "head")
    engine = create_database_engine(database_path)
    assert {"documents", "document_pages", "document_pages_fts"} <= set(
        inspect(engine).get_table_names()
    )
    engine.dispose()


def test_create_retrieve_and_paginate_documents(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    service = _service(database)
    first_id = _create_document(service, filename="first.pdf")
    second_id = _create_document(service, filename="second.pdf")

    first = service.get_document(first_id)
    assert first.id == first_id
    assert first.status == DocumentStatus.UPLOADED
    assert first.page_count is None
    assert len(first.storage_key) == 32
    assert not Path(first.storage_key).is_absolute()
    assert first.created_at is not None
    assert first.created_at.tzinfo is not None
    assert first.updated_at is not None
    assert first.updated_at.tzinfo is not None

    page = service.list_documents(limit=2)
    assert len(page) == 2
    assert service.list_documents(limit=1, offset=1)[0].id == page[1].id
    assert {document.id for document in page} == {first_id, second_id}
    with pytest.raises(DocumentServiceError):
        service.get_document("../" + first_id)


def test_document_creation_validates_metadata_and_path_like_names(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    service = _service(database)
    with pytest.raises(DocumentServiceError):
        _create_document(service, filename="/tmp/private.pdf")
    with pytest.raises(DocumentServiceError):
        service.create_document(
            original_filename="sample.pdf",
            content_type="application/pdf",
            file_size=0,
            sha256="a" * 64,
        )
    with pytest.raises(DocumentServiceError):
        service.create_document(
            original_filename="sample.pdf",
            content_type="application/pdf",
            file_size=10,
            sha256="../" + "a" * 61,
        )


def test_same_checksum_is_allowed_without_ownership_scope(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    service = _service(database)
    first = _create_document(service, checksum="b" * 64)
    second = _create_document(service, checksum="b" * 64)
    assert first != second
    assert service.get_document(first).sha256 == service.get_document(second).sha256


def test_status_lifecycle_and_safe_error_codes(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    service = _service(database)
    document_id = _create_document(service)
    assert service.transition_status(document_id, DocumentStatus.QUEUED).status == "queued"
    assert service.transition_status(document_id, DocumentStatus.PROCESSING).status == "processing"
    with pytest.raises(InvalidStatusTransitionError):
        service.transition_status(document_id, DocumentStatus.COMPLETED)
    failed = service.transition_status(
        document_id,
        DocumentStatus.FAILED,
        error_code="parser_output_invalid",
    )
    assert failed.status == "failed"
    assert failed.error_code == "parser_output_invalid"
    with pytest.raises(DocumentServiceError):
        service.transition_status(
            document_id,
            DocumentStatus.QUEUED,
            error_code="sensitive /path/details",
        )
    assert service.transition_status(document_id, DocumentStatus.QUEUED).error_code is None


def test_pages_persist_in_order_and_empty_pages_are_preserved(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    service = _service(database)
    document_id = _create_document(service)
    service.transition_status(document_id, DocumentStatus.PROCESSING)
    completed = service.save_extracted_pages(document_id, _pages("first\n\n", ""))

    pages = service.get_pages(document_id)
    assert [page.page_number for page in pages] == [1, 2]
    assert pages[0].text == "first\n\n"
    assert pages[0].text_norm == "first"
    assert pages[1].text == ""
    assert pages[1].text_norm == ""
    assert completed.status == "completed"
    assert completed.page_count == 2
    assert completed.extractor == "text_layer"
    assert completed.processed_at is not None
    assert completed.processed_at.tzinfo is not None
    assert all(not hasattr(page, "source_path") for page in pages)
    with database[0].connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM document_pages_fts WHERE document_pages_fts MATCH 'first'"
            ).scalar_one()
            == 1
        )


def test_page_duplicate_and_invalid_transition_are_rejected(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    service = _service(database)
    document_id = _create_document(service)
    with pytest.raises(InvalidStatusTransitionError):
        service.save_extracted_pages(document_id, _pages("not processing"))
    service.transition_status(document_id, DocumentStatus.PROCESSING)
    duplicate = (_pages("first", "second")[0], _pages("first", "second")[0])
    with pytest.raises(DocumentServiceError, match="contiguous"):
        service.save_extracted_pages(document_id, duplicate)


def test_database_enforces_unique_pages_and_foreign_keys(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    engine, sessions = database
    service = _service(database)
    document_id = _complete_document(service, "persisted")
    duplicate = DocumentPage(
        document_id=document_id,
        page_number=1,
        text="duplicate",
        text_norm="duplicate",
        language="auto",
        extractor="text_layer",
    )
    with pytest.raises(IntegrityError):
        with sessions.begin() as session:
            session.add(duplicate)
            session.flush()

    orphan = DocumentPage(
        document_id=uuid4().hex,
        page_number=1,
        text="orphan",
        text_norm="orphan",
        language="auto",
        extractor="text_layer",
    )
    with pytest.raises(IntegrityError):
        with sessions.begin() as session:
            session.add(orphan)
            session.flush()

    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1


def test_page_replacement_rolls_back_after_database_failure(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    engine, _sessions = database
    service = _service(database)
    document_id = _complete_document(service, "old page")
    service.transition_status(document_id, DocumentStatus.QUEUED)
    service.transition_status(document_id, DocumentStatus.PROCESSING)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER reject_page_update BEFORE UPDATE ON document_pages "
            "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )

    with pytest.raises(PersistenceError):
        service.save_extracted_pages(document_id, _pages("new page"))

    assert service.get_document(document_id).status == "processing"
    assert [page.text for page in service.get_pages(document_id)] == ["old page"]
    with engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM document_pages_fts WHERE document_pages_fts MATCH 'old'"
            ).scalar_one()
            == 1
        )
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM document_pages_fts WHERE document_pages_fts MATCH 'new'"
            ).scalar_one()
            == 0
        )
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TRIGGER reject_page_update")


def test_reprocessing_replaces_pages_atomically(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    service = _service(database)
    document_id = _complete_document(service, "old page")
    original_page_id = service.get_pages(document_id)[0].id
    service.transition_status(document_id, DocumentStatus.QUEUED)
    service.transition_status(document_id, DocumentStatus.PROCESSING)
    service.save_extracted_pages(document_id, _pages("new page", ""))
    pages = service.get_pages(document_id)
    assert [page.text for page in pages] == ["new page", ""]
    assert pages[0].id == original_page_id
    assert service.get_document(document_id).page_count == 2


def test_deleting_document_cascades_to_pages(
    database: tuple[Engine, sessionmaker[Session]],
) -> None:
    engine, sessions = database
    service = _service(database)
    document_id = _complete_document(service, "page text")
    service.delete_document(document_id)
    with pytest.raises(DocumentNotFoundError):
        service.get_document(document_id)
    with sessions() as session:
        assert (
            session.scalar(select(DocumentPage.id).where(DocumentPage.document_id == document_id))
            is None
        )
    with engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM document_pages_fts WHERE document_pages_fts MATCH 'page'"
            ).scalar_one()
            == 0
        )
