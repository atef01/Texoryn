"""Opt-in real multilingual evaluation for the configured local embedding model."""

import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.embeddings.sentence_transformers import SentenceTransformersProvider
from app.vectorstores.contracts import EmbeddingGeneration, PageVector
from app.vectorstores.qdrant import QdrantVectorStore

_RUN_MODEL_TESTS = os.environ.get("TEXORYN_A12_RUN_MODEL_TESTS") == "1"
_QDRANT_URL = os.environ.get("TEXORYN_A12_QDRANT_URL")


@pytest.mark.skipif(
    not _RUN_MODEL_TESTS,
    reason="set TEXORYN_A12_RUN_MODEL_TESTS=1 to download/load the configured model",
)
def test_bge_m3_multilingual_retrieval_against_real_qdrant(tmp_path: Path) -> None:
    if not _QDRANT_URL:
        pytest.skip("set TEXORYN_A12_QDRANT_URL to an isolated Qdrant service")
    pytest.importorskip("sentence_transformers")

    settings = Settings(
        environment="test",
        data_dir=tmp_path / "data",
        database_path=tmp_path / "semantic.sqlite3",
        document_storage_dir=tmp_path / "documents",
        semantic_enabled=True,
        embedding_provider="sentence-transformers",
        embedding_model="BAAI/bge-m3",
        embedding_dimension=1024,
        embedding_device="cpu",
        embedding_timeout_seconds=300,
        vector_store_provider="qdrant",
        qdrant_url=_QDRANT_URL,
    )
    provider = SentenceTransformersProvider(settings)
    store = QdrantVectorStore(settings)
    generation = EmbeddingGeneration(
        id=uuid4().hex,
        identity=provider.identity,
        vector_store="qdrant",
        state="indexing",
        index_strategy="qdrant_hnsw",
        created_at=datetime.now(UTC).isoformat(),
        vector_store_endpoint=_QDRANT_URL,
    )
    samples = (
        (
            "en",
            "What is the capital city of France?",
            "The capital city of France is Paris.",
        ),
        (
            "fr",
            "Quelle est la capitale de la France ?",
            "La capitale de la France est Paris.",
        ),
        (
            "ar",
            "ما هي عاصمة فرنسا؟",
            "عاصمة فرنسا هي باريس.",
        ),
    )
    document_ids = {language: uuid4().hex for language, _query, _passage in samples}
    page_ids = {language: uuid4().hex for language, _query, _passage in samples}
    fingerprints = {language: uuid4().hex * 2 for language, _q, _p in samples}

    async def evaluate() -> tuple[tuple[str, tuple[str, ...]], ...]:
        passages = [passage for _language, _query, passage in samples]
        vectors = await provider.embed_documents(passages)
        store.ensure_generation(generation)
        store.upsert(
            generation,
            tuple(
                PageVector(
                    document_id=document_ids[language],
                    page_id=page_ids[language],
                    page_number=1,
                    content_fingerprint=fingerprints[language],
                    vector=vector,
                )
                for (language, _query, _passage), vector in zip(samples, vectors, strict=True)
            ),
        )
        rankings = []
        for language, query, _passage in samples:
            query_vector = await provider.embed_query(query)
            matches = store.search(generation, query_vector, limit=3)
            rankings.append((language, tuple(match.page_id for match in matches)))
        return tuple(rankings)

    try:
        rankings = asyncio.run(evaluate())
        actual = dict(rankings)
        print(f"model={provider.identity.model}; rankings={actual}")
        for language, _query, _passage in samples:
            assert actual[language][0] == page_ids[language]
    finally:
        store.delete_generation(generation)
