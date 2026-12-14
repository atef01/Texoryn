"""Lazy construction of the configured embedding and vector-store adapters."""

import httpx
from sqlalchemy import Engine

from app.core.config import Settings
from app.embeddings.contracts import EmbeddingIdentity, EmbeddingProvider
from app.embeddings.ollama import OllamaEmbeddingProvider
from app.embeddings.openai import OpenAIEmbeddingProvider
from app.embeddings.sentence_transformers import SentenceTransformersProvider
from app.vectorstores.contracts import EmbeddingGeneration, VectorStore
from app.vectorstores.pgvector import PgVectorStore
from app.vectorstores.qdrant import QdrantVectorStore


class SemanticProviders:
    """Resolve adapters by persisted generation identity without eager service calls."""

    def __init__(
        self,
        settings: Settings,
        engine: Engine,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._http_client = http_client
        self._embeddings: dict[EmbeddingIdentity, EmbeddingProvider] = {}
        self._vector_stores: dict[tuple[str, str | None], VectorStore] = {}

    def embedding(self, identity: EmbeddingIdentity) -> EmbeddingProvider:
        cached = self._embeddings.get(identity)
        if cached is not None:
            return cached
        provider_settings = self._settings.model_copy(
            update={
                "semantic_enabled": True,
                "embedding_provider": identity.provider,
                "embedding_model": identity.model,
                "embedding_dimension": identity.dimension,
                "embedding_device": identity.device or "cpu",
                "ollama_url": identity.endpoint or self._settings.ollama_url,
            }
        )
        if identity.provider == "sentence-transformers":
            provider: EmbeddingProvider = SentenceTransformersProvider(provider_settings)
        elif identity.provider == "openai":
            if self._http_client is None:
                raise RuntimeError("an HTTP client is required for OpenAI embeddings")
            provider = OpenAIEmbeddingProvider(self._http_client, provider_settings)
        elif identity.provider == "ollama":
            if self._http_client is None:
                raise RuntimeError("an HTTP client is required for Ollama embeddings")
            provider = OllamaEmbeddingProvider(self._http_client, provider_settings)
        else:
            raise ValueError(f"unsupported embedding provider: {identity.provider}")
        self._embeddings[identity] = provider
        return provider

    def vector_store(self, generation: EmbeddingGeneration) -> VectorStore:
        key = (generation.vector_store, generation.vector_store_endpoint)
        cached = self._vector_stores.get(key)
        if cached is not None:
            return cached
        if generation.vector_store == "pgvector":
            provider: VectorStore = PgVectorStore(self._engine)
        elif generation.vector_store == "qdrant":
            provider_settings = self._settings.model_copy(
                update={
                    "vector_store_provider": "qdrant",
                    "qdrant_url": (generation.vector_store_endpoint or self._settings.qdrant_url),
                }
            )
            provider = QdrantVectorStore(provider_settings)
        else:
            raise ValueError(f"unsupported vector store: {generation.vector_store}")
        self._vector_stores[key] = provider
        return provider
