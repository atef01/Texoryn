"""Controlled adapter tests that do not download models or contact providers."""

import asyncio
import json
import sys
from types import ModuleType

import httpx
import pytest

from app.core.config import Settings
from app.embeddings.contracts import EmbeddingProviderError
from app.embeddings.ollama import OllamaEmbeddingProvider
from app.embeddings.openai import OpenAIEmbeddingProvider
from app.embeddings.sentence_transformers import SentenceTransformersProvider


def _settings(tmp_path, **overrides) -> Settings:
    values = {
        "environment": "test",
        "data_dir": tmp_path / "data",
        "database_path": tmp_path / "db.sqlite3",
        "document_storage_dir": tmp_path / "documents",
        "semantic_enabled": True,
        "embedding_model": "configured-model",
        "embedding_dimension": 2,
    }
    values.update(overrides)
    return Settings(
        **values,
    )


def test_sentence_transformers_loads_lazily_and_uses_validated_batches(
    tmp_path,
    monkeypatch,
) -> None:
    calls: list[tuple[str, tuple[str, ...]]] = []

    class FakeModel:
        def encode_document(self, texts, **kwargs):
            assert kwargs["normalize_embeddings"] is False
            calls.append(("document", tuple(texts)))
            return [[3.0, 4.0] for _ in texts]

        def encode_query(self, texts, **kwargs):
            calls.append(("query", tuple(texts)))
            return [[0.0, 2.0] for _ in texts]

    module = ModuleType("sentence_transformers")
    module.SentenceTransformer = lambda *_args, **_kwargs: FakeModel()
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)
    provider = SentenceTransformersProvider(_settings(tmp_path))

    assert provider._model is None
    documents = asyncio.run(provider.embed_documents(("one", "two")))
    query = asyncio.run(provider.embed_query("query"))

    assert provider._model is not None
    assert documents == ((0.6, 0.8), (0.6, 0.8))
    assert query == (0.0, 1.0)
    assert calls == [("document", ("one", "two")), ("query", ("query",))]


def test_sentence_transformers_rejects_empty_or_oversized_batches(tmp_path) -> None:
    settings = _settings(tmp_path, embedding_batch_size=1)
    provider = SentenceTransformersProvider(settings)

    with pytest.raises(EmbeddingProviderError, match="batch"):
        asyncio.run(provider.embed_documents(()))
    with pytest.raises(EmbeddingProviderError, match="batch"):
        asyncio.run(provider.embed_documents(("one", "two")))


def test_openai_adapter_orders_and_normalizes_batch_results(tmp_path) -> None:
    requests: list[dict[str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.0, 2.0]},
                    {"index": 0, "embedding": [3.0, 4.0]},
                ],
                "model": "text-embedding-3-small",
            },
        )

    settings = _settings(
        tmp_path,
        embedding_provider="openai",
        embedding_model="text-embedding-3-small",
        embedding_openai_api_key="test-secret",
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    provider = OpenAIEmbeddingProvider(client, settings)
    try:
        vectors = asyncio.run(provider.embed_documents(("first", "second")))
    finally:
        asyncio.run(client.aclose())

    assert vectors == ((0.6, 0.8), (0.0, 1.0))
    assert requests[0]["input"] == ["first", "second"]
    assert requests[0]["dimensions"] == 2
    assert requests[0]["encoding_format"] == "float"


def test_openai_missing_credential_does_not_make_a_request(tmp_path) -> None:
    settings = _settings(tmp_path, embedding_provider="openai")
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: pytest.fail("unexpected external request"))
    )
    provider = OpenAIEmbeddingProvider(client, settings)
    try:
        with pytest.raises(EmbeddingProviderError) as raised:
            asyncio.run(provider.embed_query("query"))
    finally:
        asyncio.run(client.aclose())

    assert raised.value.code == "embedding_credentials_missing"
    assert not provider.check_available()


def test_openai_rate_limit_is_retryable_and_response_errors_are_safe(tmp_path) -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(429, text="private body"))
    )
    settings = _settings(
        tmp_path,
        embedding_provider="openai",
        embedding_openai_api_key="test-secret",
    )
    provider = OpenAIEmbeddingProvider(client, settings)
    try:
        with pytest.raises(EmbeddingProviderError) as raised:
            asyncio.run(provider.embed_query("private document text"))
    finally:
        asyncio.run(client.aclose())

    assert raised.value.retryable
    assert "private" not in str(raised.value)


def test_ollama_adapter_uses_batch_endpoint_and_validates_dimension(tmp_path) -> None:
    requests: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(200, json={"embeddings": [[5.0, 12.0], [1.0, 0.0]]})

    settings = _settings(tmp_path, embedding_provider="ollama")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    provider = OllamaEmbeddingProvider(client, settings)
    try:
        vectors = asyncio.run(provider.embed_documents(("one", "two")))
    finally:
        asyncio.run(client.aclose())

    assert requests == ["http://127.0.0.1:11434/api/embed"]
    assert vectors == ((5 / 13, 12 / 13), (1.0, 0.0))


def test_ollama_invalid_output_dimensions_fail_safely(tmp_path) -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"embeddings": [[1.0, 2.0, 3.0]]})
        )
    )
    provider = OllamaEmbeddingProvider(client, _settings(tmp_path, embedding_provider="ollama"))
    try:
        with pytest.raises(EmbeddingProviderError) as raised:
            asyncio.run(provider.embed_query("query"))
    finally:
        asyncio.run(client.aclose())

    assert raised.value.code == "embedding_dimension_mismatch"
