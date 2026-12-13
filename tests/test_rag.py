"""Grounded answer retrieval, provider, citation, API, and end-to-end tests."""

import asyncio
import json
import sys
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.composition import create_worker_runtime
from app.core.config import Settings
from app.infrastructure.database import create_database_engine, create_session_factory
from app.llm.openai import OpenAIChatProvider
from app.llm.provider import (
    ProviderCompletion,
    ProviderNotConfigured,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)
from app.main import create_app
from app.parsers.models import ExtractedPage
from app.retrieval.context import ContextBuilder
from app.retrieval.models import RetrievedEvidence
from app.retrieval.service import AnswerOutputError, AnswerService
from app.search.orchestrator import SearchOrchestrator
from app.search.service import SearchService
from app.storage.documents import DocumentNotFoundError, DocumentService, DocumentStatus

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PDF_BYTES = b"%PDF-1.7\nrag fixture\n%%EOF\n"
MODEL_OUTPUT = {
    "claims": [{"text": "The answer is amber.", "sources": ["S1"]}],
    "insufficient_evidence": False,
}


class FakeProvider:
    def __init__(self, content: str | None = None, error: Exception | None = None) -> None:
        self.content = content or json.dumps(MODEL_OUTPUT)
        self.error = error
        self.calls: list[tuple[str, str, int]] = []

    async def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
    ) -> ProviderCompletion:
        self.calls.append((system_prompt, user_prompt, max_output_tokens))
        if self.error is not None:
            raise self.error
        return ProviderCompletion(self.content, "fake", "fake-model")


@pytest.fixture
def database(
    tmp_path: Path,
) -> tuple[Engine, sessionmaker[Session], DocumentService, SearchService]:
    path = tmp_path / "rag.sqlite3"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_path"] = path
    command.upgrade(config, "head")
    engine = create_database_engine(path)
    sessions = create_session_factory(engine)
    yield engine, sessions, DocumentService(sessions), SearchService(sessions)
    engine.dispose()


def _create_document(service: DocumentService, filename: str = "answer.pdf") -> str:
    return service.create_document(
        original_filename=filename,
        content_type="application/pdf",
        file_size=len(PDF_BYTES),
        sha256=uuid4().hex + uuid4().hex,
    ).id


def _complete_document(service: DocumentService, *texts: str, filename: str = "answer.pdf") -> str:
    document_id = _create_document(service, filename)
    service.transition_status(document_id, DocumentStatus.PROCESSING)
    total = len(texts)
    service.save_extracted_pages(
        document_id,
        tuple(
            ExtractedPage(
                source_filename=filename,
                source_path="/private/internal/source.pdf",
                page=number,
                page_count=total,
                language="en",
                extractor="text_layer",
                ocr=False,
                ocr_confidence=None,
                text=text,
                text_norm=" ".join(part for line in text.split("\n") if (part := line.strip())),
            )
            for number, text in enumerate(texts, start=1)
        ),
    )
    return document_id


def _answer_service(
    documents: DocumentService,
    search: SearchService,
    provider: FakeProvider | None,
    *,
    max_pages: int = 5,
    max_context_chars: int = 12000,
    max_page_chars: int = 6000,
) -> AnswerService:
    return AnswerService(
        SearchOrchestrator(search),
        documents,
        provider,
        max_retrieval_pages=max_pages,
        max_context_chars=max_context_chars,
        max_page_chars=max_page_chars,
        max_output_tokens=256,
    )


def test_retrieval_is_lexical_completed_only_and_document_filtered(
    database: tuple[Engine, sessionmaker[Session], DocumentService, SearchService],
) -> None:
    _engine, _sessions, documents, search = database
    first_id = _complete_document(
        documents,
        "The unique cobalt result is seven.",
        "A different page mentions quartz.",
        filename="first.pdf",
    )
    second_id = _complete_document(
        documents,
        "The unique cobalt result is eight.",
        filename="second.pdf",
    )
    failed_id = _complete_document(
        documents,
        "The unique cobalt result is nine.",
        filename="failed.pdf",
    )
    documents.transition_status(failed_id, DocumentStatus.QUEUED)
    documents.transition_status(failed_id, DocumentStatus.PROCESSING)
    documents.transition_status(
        failed_id,
        DocumentStatus.FAILED,
        error_code="parser_failed",
    )
    uploaded_id = _create_document(documents, "unprocessed.pdf")
    provider = FakeProvider()
    service = _answer_service(documents, search, provider)

    async def run() -> None:
        result = await service.answer("What is the unique cobalt result?")
        assert result.evidence_count == 2
        assert {citation.document_id for citation in result.citations} <= {first_id, second_id}

        limited_provider = FakeProvider()
        limited = await _answer_service(
            documents,
            search,
            limited_provider,
            max_pages=1,
        ).answer("What is the unique cobalt result?")
        assert limited.evidence_count == 1

        restricted = await service.answer(
            "What is the unique cobalt result?",
            document_id=second_id,
        )
        assert restricted.evidence_count == 1
        assert restricted.citations[0].document_id == second_id

        no_match = await service.answer("unfindablezzzz")
        assert no_match.insufficient_evidence
        assert no_match.evidence_count == 0

        with pytest.raises(DocumentNotFoundError):
            await service.answer("cobalt", document_id=uuid4().hex)

    asyncio.run(run())
    assert uploaded_id not in {
        evidence["document_id"]
        for _system_prompt, user_prompt, _tokens in provider.calls
        for evidence in json.loads(user_prompt)["evidence"]
    }
    assert len(provider.calls) == 2
    system_prompt, user_prompt, _max_tokens = provider.calls[0]
    assert "untrusted quoted data" in system_prompt
    assert "/private/internal" not in user_prompt
    payload = json.loads(user_prompt)
    assert payload["evidence"][0]["document_id"] in {first_id, second_id}
    assert payload["evidence"][0]["page_number"] == 1


def test_empty_retrieval_never_calls_provider_and_missing_provider_is_explicit(
    database: tuple[Engine, sessionmaker[Session], DocumentService, SearchService],
) -> None:
    _engine, _sessions, documents, search = database
    provider = FakeProvider()
    service = _answer_service(documents, search, provider)
    no_terms = asyncio.run(service.answer("🤖"))
    assert no_terms.insufficient_evidence
    assert not provider.calls

    document_id = _complete_document(documents, "configured provider token")
    unconfigured = _answer_service(documents, search, None)
    with pytest.raises(ProviderNotConfigured):
        asyncio.run(unconfigured.answer("provider token", document_id=document_id))


def test_citation_validation_drops_unknown_or_missing_sources(
    database: tuple[Engine, sessionmaker[Session], DocumentService, SearchService],
) -> None:
    _engine, _sessions, documents, search = database
    document_id = _complete_document(documents, "source token supports a claim")
    output = {
        "claims": [
            {"text": "Uncited statement.", "sources": []},
            {"text": "Invented source.", "sources": ["S999"]},
            {"text": "Grounded statement.", "sources": ["S1"]},
        ],
        "insufficient_evidence": False,
    }
    provider = FakeProvider(json.dumps(output))
    result = asyncio.run(_answer_service(documents, search, provider).answer("source token"))
    assert result.answer == "Grounded statement."
    assert result.citations[0].document_id == document_id
    assert result.citations[0].page_number == 1
    assert not result.insufficient_evidence

    fabricated_page = FakeProvider(
        json.dumps(
            {
                "claims": [
                    {
                        "text": "Claim with invented page.",
                        "sources": ["S1"],
                        "document_id": "not-retrieved",
                        "page_number": 999,
                    }
                ],
                "insufficient_evidence": False,
            }
        )
    )
    with pytest.raises(AnswerOutputError):
        asyncio.run(_answer_service(documents, search, fabricated_page).answer("source token"))

    malformed = FakeProvider('{"claims":[{"text":"no schema"}]}')
    with pytest.raises(AnswerOutputError):
        asyncio.run(_answer_service(documents, search, malformed).answer("source token"))

    uncited = FakeProvider(
        json.dumps(
            {
                "claims": [{"text": "Unsupported statement.", "sources": ["S999"]}],
                "insufficient_evidence": False,
            }
        )
    )
    rejected = asyncio.run(_answer_service(documents, search, uncited).answer("source token"))
    assert rejected.insufficient_evidence
    assert not rejected.citations
    assert rejected.answer.startswith("The available documents")


def test_context_builder_is_ordered_bounded_and_keeps_citation_metadata() -> None:
    evidence = tuple(
        RetrievedEvidence(
            source_id="",
            document_id=f"{index:032x}",
            original_filename=f"doc-{index}.pdf",
            page_number=index,
            page_text="evidence " * 100,
            relevance_score=float(index),
        )
        for index in (1, 2, 3)
    )
    builder = ContextBuilder(max_pages=3, max_context_chars=500, max_page_chars=400)
    first = builder.build(evidence)
    second = builder.build(evidence)
    assert first == second
    assert len(first.evidence) == 1
    assert len(first.serialized) <= 500
    block = json.loads(first.serialized)[0]
    assert block["source_id"] == "S1"
    assert block["document_id"] == evidence[0].document_id
    assert block["page_number"] == 1
    assert block["filename"] == "doc-1.pdf"
    assert block["text"].endswith("[truncated]")
    assert "/private" not in first.serialized


def test_openai_provider_uses_bounded_structured_request_and_safe_errors() -> None:
    requests: list[httpx.Request] = []

    def success(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": json.dumps(MODEL_OUTPUT)}},
                ]
            },
        )

    async def check_success() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(success)) as client:
            provider = OpenAIChatProvider(client, api_key="secret-test-key", model="gpt-4o-mini")
            completion = await provider.generate(
                system_prompt="system",
                user_prompt="question and evidence",
                max_output_tokens=128,
            )
        assert completion.provider == "openai"
        assert completion.model == "gpt-4o-mini"
        assert json.loads(completion.content) == MODEL_OUTPUT

    asyncio.run(check_success())
    request = requests[0]
    body = json.loads(request.content)
    assert request.headers["authorization"] == "Bearer secret-test-key"
    assert body["max_completion_tokens"] == 128
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["response_format"]["json_schema"]["schema"]["additionalProperties"] is False

    async def check_error(
        handler,
        error_type: type[Exception],
    ) -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = OpenAIChatProvider(client, api_key="sensitive", model="gpt-4o-mini")
            with pytest.raises(error_type) as caught:
                await provider.generate(
                    system_prompt="system",
                    user_prompt="evidence",
                    max_output_tokens=64,
                )
            assert "sensitive" not in str(caught.value)

    asyncio.run(check_error(lambda _request: httpx.Response(429), ProviderRateLimited))
    asyncio.run(check_error(lambda _request: httpx.Response(500), ProviderUnavailable))
    asyncio.run(
        check_error(
            lambda _request: httpx.Response(200, json={"choices": []}),
            ProviderUnavailable,
        )
    )

    def timeout(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("provider timed out")

    asyncio.run(check_error(timeout, ProviderTimeout))


def test_answer_api_validation_provider_errors_and_safe_response(tmp_path: Path) -> None:
    database_path = tmp_path / "api.sqlite3"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_path"] = database_path
    command.upgrade(config, "head")
    engine = create_database_engine(database_path)
    sessions = create_session_factory(engine)
    documents = DocumentService(sessions)
    document_id = _complete_document(documents, "answer-specific blue heron token")
    engine.dispose()

    async def request_case(provider: FakeProvider | None, supplied_document: str) -> None:
        settings = Settings(
            environment="test",
            database_path=database_path,
            document_storage_dir=tmp_path / "documents",
        )
        app = create_app(settings, llm_provider=provider)
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://test",
            ) as client:
                valid = await client.post(
                    "/api/v1/answers",
                    json={
                        "question": "What is the answer-specific blue heron token?",
                        "document_id": supplied_document,
                    },
                )
                assert valid.status_code == 200
                result = valid.json()["data"]
                assert result["answer"] == "The answer is amber."
                assert result["citations"] == [
                    {
                        "document_id": document_id,
                        "original_filename": "answer.pdf",
                        "page_number": 1,
                    }
                ]
                assert result["retrieved_evidence_count"] == 1
                assert result["provider"] == "fake"
                assert "storage_key" not in valid.text
                assert str(tmp_path) not in valid.text

                whitespace = await client.post("/api/v1/answers", json={"question": "   "})
                too_long = await client.post(
                    "/api/v1/answers",
                    json={"question": "long " * 500},
                )
                missing_document = await client.post(
                    "/api/v1/answers",
                    json={"question": "heron", "document_id": uuid4().hex},
                )
                assert whitespace.status_code == too_long.status_code == 422
                assert missing_document.status_code == 404

    asyncio.run(request_case(FakeProvider(), document_id))

    async def request_unconfigured_provider() -> None:
        app = create_app(
            Settings(
                environment="test",
                database_path=database_path,
                document_storage_dir=tmp_path / "documents",
            )
        )
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://test",
            ) as client:
                response = await client.post(
                    "/api/v1/answers",
                    json={"question": "heron", "document_id": document_id},
                )
                assert response.status_code == 503
                assert response.json()["error"]["code"] == "llm_not_configured"
                oversized = await client.post(
                    "/api/v1/answers",
                    content=b'{"question":"' + b"x" * (16 * 1024) + b'"}',
                    headers={"content-type": "application/json"},
                )
                assert oversized.status_code == 413
                assert oversized.json()["error"]["code"] == "request_too_large"

    asyncio.run(request_unconfigured_provider())

    async def request_provider_error(
        error: Exception,
        expected_status: int,
        expected_code: str,
    ) -> None:
        app = create_app(
            Settings(
                environment="test",
                database_path=database_path,
                document_storage_dir=tmp_path / "documents",
            ),
            llm_provider=FakeProvider(error=error),
        )
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://test",
            ) as client:
                response = await client.post(
                    "/api/v1/answers",
                    json={"question": "heron", "document_id": document_id},
                )
                assert response.status_code == expected_status
                assert response.json()["error"]["code"] == expected_code
                assert "sensitive" not in response.text

    asyncio.run(
        request_provider_error(ProviderTimeout("sensitive"), 504, "answer_generation_timeout")
    )
    asyncio.run(
        request_provider_error(
            ProviderRateLimited("sensitive"),
            503,
            "answer_provider_rate_limited",
        )
    )
    asyncio.run(
        request_provider_error(
            ProviderUnavailable("sensitive"),
            502,
            "answer_provider_failed",
        )
    )


def test_end_to_end_upload_worker_retrieval_and_cited_answer(tmp_path: Path) -> None:
    parser = tmp_path / "fake-parser"
    parser_program = """
import json
import sys
from pathlib import Path
args = sys.argv[1:]
source = Path(args[0])
record = {
    "source_filename": source.name,
    "source_path": str(source),
    "page": 1,
    "page_count": 1,
    "language": args[args.index("--lang") + 1],
    "extractor": "text_layer",
    "ocr": False,
    "ocr_confidence": None,
    "text": "The unique conclusion is amber.",
    "text_norm": "The unique conclusion is amber.",
}
Path(args[args.index("--out") + 1]).write_text(json.dumps(record) + "\\n", encoding="utf-8")
"""
    parser.write_text(f"#!{sys.executable}\n{parser_program}", encoding="utf-8")
    parser.chmod(0o755)
    pdfium = tmp_path / "pdfium"
    pdfium.mkdir()
    (pdfium / "libpdfium.so").write_bytes(b"test-only placeholder")
    database_path = tmp_path / "e2e.sqlite3"
    migration = Config(str(PROJECT_ROOT / "alembic.ini"))
    migration.attributes["database_path"] = database_path
    command.upgrade(migration, "head")
    settings = Settings(
        environment="test",
        database_path=database_path,
        data_dir=tmp_path / "data",
        document_storage_dir=tmp_path / "private-documents",
        parser_executable=parser,
        pdfium_dir=pdfium,
        parser_timeout_seconds=5,
    )
    provider = FakeProvider(
        json.dumps(
            {
                "claims": [{"text": "The conclusion is amber.", "sources": ["S1"]}],
                "insufficient_evidence": False,
            }
        )
    )
    app = create_app(settings, llm_provider=provider)

    async def workflow() -> None:
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                upload = await client.post(
                    "/api/v1/documents",
                    files={"file": ("sample.pdf", PDF_BYTES, "application/pdf")},
                )
                assert upload.status_code == 201
                document_id = upload.json()["data"]["id"]
                queued = await client.post(f"/api/v1/documents/{document_id}/process")
                assert queued.status_code == 202
                worker_runtime = create_worker_runtime(settings)
                try:
                    assert await worker_runtime.worker.run_once()
                finally:
                    worker_runtime.close()
                detail = await client.get(f"/api/v1/documents/{document_id}")
                assert detail.json()["data"]["status"] == "completed"
                answer = await client.post(
                    "/api/v1/answers",
                    json={"question": "What is the unique conclusion?", "document_id": document_id},
                )
                assert answer.status_code == 200
                payload = answer.json()["data"]
                assert payload["answer"] == "The conclusion is amber."
                assert payload["retrieved_evidence_count"] == 1
                assert payload["citations"] == [
                    {
                        "document_id": document_id,
                        "original_filename": "sample.pdf",
                        "page_number": 1,
                    }
                ]

    asyncio.run(workflow())
