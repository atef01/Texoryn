"""SQLite FTS5 search service, lifecycle, index, and API tests."""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.infrastructure.database import create_database_engine, create_session_factory
from app.main import create_app
from app.parsers.models import ExtractedPage
from app.persistence.contracts import PersistenceError
from app.search.service import SearchQueryError, SearchService
from app.storage.documents import DocumentService, DocumentStatus
from app.storage.models import Document, DocumentPage

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def database(
    tmp_path: Path,
) -> Iterator[tuple[Engine, sessionmaker[Session], DocumentService, SearchService]]:
    database_path = tmp_path / "db" / "search.sqlite3"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_path"] = database_path
    command.upgrade(config, "head")
    engine = create_database_engine(database_path)
    sessions = create_session_factory(engine)
    yield engine, sessions, DocumentService(sessions), SearchService(sessions)
    engine.dispose()


def _create_document(
    service: DocumentService,
    *,
    filename: str = "sample.pdf",
) -> str:
    return service.create_document(
        original_filename=filename,
        content_type="application/pdf",
        file_size=100,
        sha256=uuid4().hex + uuid4().hex,
    ).id


def _pages(*texts: str) -> tuple[ExtractedPage, ...]:
    count = len(texts)
    return tuple(
        ExtractedPage(
            source_filename="source.pdf",
            source_path="/private/fixture/source.pdf",
            page=number,
            page_count=count,
            language="en",
            extractor="text_layer",
            ocr=False,
            ocr_confidence=None,
            text=value,
            text_norm=" ".join(part for line in value.split("\n") if (part := line.strip())),
        )
        for number, value in enumerate(texts, start=1)
    )


def _complete_document(service: DocumentService, *texts: str, filename: str = "sample.pdf") -> str:
    document_id = _create_document(service, filename=filename)
    service.transition_status(document_id, DocumentStatus.PROCESSING)
    service.save_extracted_pages(document_id, _pages(*texts))
    return document_id


def test_search_supports_terms_phrases_operators_case_and_prefix(
    database: tuple[Engine, sessionmaker[Session], DocumentService, SearchService],
) -> None:
    _engine, _sessions, documents, search = database
    first_id = _complete_document(documents, "The quick brown fox", "quick fox jumps")
    second_id = _complete_document(documents, "A QUICK brown fox", filename="other.pdf")

    assert search.search("quick").total == 3
    assert search.search('"quick brown"').total == 2
    assert search.search("quick AND jumps").total == 1
    assert search.search("fox OR jumps").total == 3
    assert search.search("qui*").total == 3
    assert search.search("QUICK").total == 3
    duplicate_terms = search.search("quick quick").results
    assert len(duplicate_terms) == 3
    assert len({(result.document_id, result.page_number) for result in duplicate_terms}) == 3
    assert search.search('"quick brown"', document_id=first_id).total == 1
    assert search.search("quick", document_id=second_id).total == 1
    assert search.search("missing").total == 0


def test_sqlite_search_reports_provider_specific_ranking_and_syntax(
    database: tuple[Engine, sessionmaker[Session], DocumentService, SearchService],
) -> None:
    _engine, _sessions, documents, search = database

    assert search.capabilities.provider == "sqlite_fts"
    assert search.capabilities.ranking_method == "bm25"
    assert not search.capabilities.ranking_higher_is_better
    assert search.capabilities.supports_prefix_queries
    _complete_document(documents, "ranking metadata fixture")
    ranking = search.search("ranking").results[0].ranking
    assert ranking is not None
    assert ranking.method == "bm25"
    assert not ranking.higher_is_better


def test_search_pagination_is_bounded_and_stable(
    database: tuple[Engine, sessionmaker[Session], DocumentService, SearchService],
) -> None:
    _engine, _sessions, documents, search = database
    _complete_document(documents, "shared term", filename="a.pdf")
    _complete_document(documents, "shared term", filename="b.pdf")
    _complete_document(documents, "shared term", filename="c.pdf")

    first = search.search("shared", page=1, page_size=1)
    repeated = search.search("shared", page=1, page_size=1)
    second = search.search("shared", page=2, page_size=1)
    assert first.total == 3
    assert first.results == repeated.results
    assert first.results[0].document_id != second.results[0].document_id
    assert all(result.page_number == 1 for result in (*first.results, *second.results))
    with pytest.raises(SearchQueryError, match="page_size"):
        search.search("shared", page_size=101)
    with pytest.raises(SearchQueryError, match="page"):
        search.search("shared", page=0)


@pytest.mark.parametrize(
    ("query", "code"),
    [
        ("", "invalid_search_query"),
        ("   ", "invalid_search_query"),
        ("AND term", "invalid_search_query"),
        ("term OR", "invalid_search_query"),
        ('"unterminated', "invalid_search_query"),
        ('""', "invalid_search_query"),
        ("term NEAR other", "unsupported_search_syntax"),
        ("term NOT other", "unsupported_search_syntax"),
        ("term; DROP", "unsupported_search_syntax"),
        ('term"suffix"', "invalid_search_query"),
    ],
)
def test_invalid_search_queries_are_rejected(
    database: tuple[Engine, sessionmaker[Session], DocumentService, SearchService],
    query: str,
    code: str,
) -> None:
    _engine, _sessions, _documents, search = database
    with pytest.raises(SearchQueryError) as error:
        search.search(query)
    assert error.value.code == code


def test_query_length_and_document_id_are_validated(
    database: tuple[Engine, sessionmaker[Session], DocumentService, SearchService],
) -> None:
    _engine, _sessions, _documents, search = database
    with pytest.raises(SearchQueryError, match="256"):
        search.search("x" * 257)
    with pytest.raises(SearchQueryError) as error:
        search.search("word", document_id="../private")
    assert error.value.code == "invalid_document_id"
    with pytest.raises(SearchQueryError) as error:
        search.search('word" OR ""="')
    assert error.value.code in {"invalid_search_query", "unsupported_search_syntax"}


def test_snippets_escape_document_markup_and_mark_only_matches(
    database: tuple[Engine, sessionmaker[Session], DocumentService, SearchService],
) -> None:
    _engine, _sessions, documents, search = database
    _complete_document(
        documents,
        'before <script>alert("x")</script> matched after',
    )

    result = search.search("matched").results[0]
    assert "<script>" not in result.snippet
    assert "&lt;script&gt;" in result.snippet
    assert "<mark>matched</mark>" in result.snippet


def test_only_completed_documents_are_searchable(
    database: tuple[Engine, sessionmaker[Session], DocumentService, SearchService],
) -> None:
    _engine, sessions, documents, search = database
    completed = _complete_document(documents, "shared lifecycle token")
    uploaded = _complete_document(documents, "shared lifecycle token")
    queued = _complete_document(documents, "shared lifecycle token")
    processing = _complete_document(documents, "shared lifecycle token")
    failed = _complete_document(documents, "shared lifecycle token")

    with sessions.begin() as session:
        session.get(Document, uploaded).status = "uploaded"
    for document_id in (queued, processing, failed):
        documents.transition_status(document_id, DocumentStatus.QUEUED)
    documents.transition_status(processing, DocumentStatus.PROCESSING)
    documents.transition_status(failed, DocumentStatus.PROCESSING)
    documents.transition_status(failed, DocumentStatus.FAILED, error_code="parser_failed")
    with sessions() as session:
        assert session.get(Document, queued).status == "queued"
        assert session.get(Document, processing).status == "processing"
        assert session.get(Document, failed).status == "failed"

    matches = search.search("lifecycle")
    assert matches.total == 1
    assert matches.results[0].document_id == completed


def test_page_update_delete_and_document_cascade_keep_index_consistent(
    database: tuple[Engine, sessionmaker[Session], DocumentService, SearchService],
) -> None:
    engine, sessions, documents, search = database
    updated_id = _complete_document(documents, "original indexed phrase")
    with sessions.begin() as session:
        page = session.scalar(select(DocumentPage).where(DocumentPage.document_id == updated_id))
        page.text = "replacement indexed phrase"
        page.text_norm = "replacement indexed phrase"

    assert search.search('"original indexed"').total == 0
    assert search.search('"replacement indexed"').total == 1
    with sessions.begin() as session:
        page = session.scalar(select(DocumentPage).where(DocumentPage.document_id == updated_id))
        session.delete(page)
    assert search.search("replacement").total == 0

    cascade_id = _complete_document(documents, "cascadetoken")
    documents.delete_document(cascade_id)
    assert search.search("cascadetoken").total == 0
    with engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM document_pages_fts "
                "WHERE document_pages_fts MATCH 'cascadetoken'"
            ).scalar_one()
            == 0
        )


def test_atomic_page_replacement_and_rollback_preserve_fts_rows(
    database: tuple[Engine, sessionmaker[Session], DocumentService, SearchService],
) -> None:
    engine, sessions, documents, search = database
    document_id = _complete_document(documents, "previous complete result")
    documents.transition_status(document_id, DocumentStatus.QUEUED)
    documents.transition_status(document_id, DocumentStatus.PROCESSING)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER reject_search_page BEFORE UPDATE ON document_pages "
            "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )

    with pytest.raises(PersistenceError):
        documents.save_extracted_pages(document_id, _pages("uncommitted replacement"))
    assert documents.get_pages(document_id)[0].text == "previous complete result"
    documents.transition_status(
        document_id,
        DocumentStatus.FAILED,
        error_code="processing_persistence_failed",
    )
    assert search.search("previous").total == 0
    with engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM document_pages_fts WHERE document_pages_fts MATCH 'previous'"
            ).scalar_one()
            == 1
        )
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM document_pages_fts "
                "WHERE document_pages_fts MATCH 'uncommitted'"
            ).scalar_one()
            == 0
        )
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TRIGGER reject_search_page")

    documents.transition_status(document_id, DocumentStatus.QUEUED)
    documents.transition_status(document_id, DocumentStatus.PROCESSING)
    documents.save_extracted_pages(document_id, _pages("committed replacement"))
    assert search.search("previous").total == 0
    assert search.search("committed").total == 1


def test_search_api_validation_filtering_pagination_and_safe_response(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "api-search.sqlite3"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_path"] = database_path
    command.upgrade(config, "head")
    engine = create_database_engine(database_path)
    try:
        sessions = create_session_factory(engine)
        documents = DocumentService(sessions)
        document_id = _complete_document(
            documents,
            'visible result <img src=x onerror="alert(1)">',
            "visible second page",
            filename="manual.pdf",
        )
        settings = Settings(
            environment="test",
            database_path=database_path,
            document_storage_dir=tmp_path / "documents",
        )
        assert settings.database_path == database_path
        application = create_app(settings)

        async def exercise_api() -> None:
            async with application.router.lifespan_context(application):
                async with AsyncClient(
                    transport=ASGITransport(app=application),
                    base_url="http://test",
                ) as client:
                    response = await client.get(
                        "/api/v1/search",
                        params={"q": "result", "page_size": 1, "document_id": document_id},
                    )
                    payload = response.json()
                    assert response.status_code == 200
                    assert payload["status"] == "ok"
                    assert payload["data"]["query"] == "result"
                    assert payload["data"]["total"] == 1
                    assert payload["data"]["page_size"] == 1
                    assert payload["data"]["results"][0]["document_id"] == document_id
                    assert payload["data"]["results"][0]["original_filename"] == "manual.pdf"
                    assert "storage_key" not in payload["data"]["results"][0]
                    assert "/private" not in response.text
                    assert "<img" not in payload["data"]["results"][0]["snippet"]
                    assert "&lt;img" in payload["data"]["results"][0]["snippet"]

                    second_page = await client.get(
                        "/api/v1/search",
                        params={"q": "visible", "page": 2, "page_size": 1},
                    )
                    assert second_page.status_code == 200
                    assert second_page.json()["data"]["total"] == 2
                    assert len(second_page.json()["data"]["results"]) == 1

                    missing_query = await client.get("/api/v1/search")
                    invalid_query = await client.get("/api/v1/search", params={"q": "   "})
                    invalid_syntax = await client.get("/api/v1/search", params={"q": "term OR"})
                    invalid_page = await client.get(
                        "/api/v1/search", params={"q": "visible", "page": 0}
                    )
                    invalid_document = await client.get(
                        "/api/v1/search",
                        params={"q": "visible", "document_id": "not-a-uuid"},
                    )
                    missing_document = await client.get(
                        "/api/v1/search",
                        params={"q": "visible", "document_id": uuid4().hex},
                    )
                    sql_input = await client.get(
                        "/api/v1/search",
                        params={"q": 'visible" OR "x"="x'},
                    )
                    assert missing_query.status_code == 422
                    assert invalid_query.status_code == 422
                    assert invalid_syntax.status_code == 422
                    assert invalid_page.status_code == 422
                    assert invalid_document.status_code == 422
                    assert missing_document.status_code == 200
                    assert missing_document.json()["data"]["total"] == 0
                    assert sql_input.status_code == 422
                    assert "sqlite" not in sql_input.text.lower()

        asyncio.run(exercise_api())
    finally:
        engine.dispose()
