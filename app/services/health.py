"""Bounded health checks and sanitized runtime capability discovery."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.embeddings.contracts import EmbeddingIdentity
from app.embeddings.generations import _to_generation
from app.embeddings.providers import SemanticProviders
from app.ingestion.contracts import ProcessingJobProvider
from app.parsers.contracts import ParserProvider
from app.persistence.contracts import DatabaseProvider
from app.search.contracts import SearchProvider
from app.storage.contracts import DocumentStorage
from app.storage.models import (
    EmbeddingCleanupOutbox,
    EmbeddingGenerationRow,
    EmbeddingIndexJob,
    SemanticIndexState,
)

HealthState = Literal["healthy", "unhealthy", "not_configured", "not_applicable"]

_HEALTHY_MESSAGE = "Dependency is available."
_UNHEALTHY_MESSAGE = "Dependency is unavailable."


@dataclass(frozen=True, slots=True)
class DependencyStatus:
    provider: str | None
    configured: bool
    status: HealthState
    message: str


class SystemStatusService:
    """Application-level health and capability service over existing providers."""

    def __init__(
        self,
        settings: Settings,
        *,
        database: DatabaseProvider,
        storage: DocumentStorage,
        parser: ParserProvider,
        search: SearchProvider,
        jobs: ProcessingJobProvider,
        sessions: sessionmaker[Session] | None = None,
        semantic_providers: SemanticProviders | None = None,
        probe_timeout_seconds: float = 0.75,
    ) -> None:
        self._settings = settings
        self._database = database
        self._storage = storage
        self._parser = parser
        self._search = search
        self._jobs = jobs
        self._sessions = sessions
        self._semantic_providers = semantic_providers
        self._probe_timeout_seconds = probe_timeout_seconds
        self._parser_configured = (
            settings.parser_executable is not None and settings.pdfium_dir is not None
        )
        self._llm_configured = (
            settings.llm_provider == "openai"
            and settings.llm_api_key is not None
            and bool(settings.llm_api_key.get_secret_value().strip())
        )

    async def check_readiness(self) -> dict[str, DependencyStatus]:
        """Check only the database and storage needed for basic API operations."""
        results = await asyncio.gather(
            self._probe(
                self._settings.database_provider,
                True,
                self._check_database,
            ),
            self._probe(
                self._settings.storage_provider,
                True,
                self._storage.check_available,
            ),
        )
        return {"database": results[0], "storage": results[1]}

    async def check_dependencies(self) -> dict[str, DependencyStatus]:
        """Probe configured local providers; never contact external services."""
        parser_status, llm_status, semantic_health = await asyncio.gather(
            self._probe(
                self._settings.parser_provider,
                self._parser_configured,
                self._parser.check_available,
                not_configured_message="Parser executable and PDFium paths are not configured.",
            ),
            self._llm_status(),
            self._semantic_health(),
        )
        database_status, storage_status, search_status, jobs_status = await asyncio.gather(
            self._probe(
                self._settings.database_provider,
                True,
                self._check_database,
            ),
            self._probe(
                self._settings.storage_provider,
                True,
                self._storage.check_available,
            ),
            self._probe(
                self._settings.search_provider,
                True,
                self._search.check_available,
            ),
            self._probe(
                self._settings.jobs_provider,
                True,
                self._jobs.check_available,
            ),
        )
        text_layer_status = parser_status
        return {
            "database": database_status,
            "storage": storage_status,
            "parser": parser_status,
            "search": search_status,
            "jobs": jobs_status,
            "llm": llm_status,
            "text_layer": text_layer_status,
            "ocr": DependencyStatus(
                provider=None,
                configured=False,
                status="not_applicable",
                message="OCR is disabled; its runtime and trained-data blockers are unresolved.",
            ),
            "semantic_search": semantic_health[0],
            "semantic_index": semantic_health[1],
        }

    async def discover_capabilities(self) -> dict[str, object]:
        """Describe implemented features and the current installation's local readiness."""
        dependencies = await self.check_dependencies()
        database_available = dependencies["database"].status == "healthy"
        storage_available = dependencies["storage"].status == "healthy"
        parser_available = dependencies["parser"].status == "healthy"
        search_available = dependencies["search"].status == "healthy"
        jobs_available = dependencies["jobs"].status == "healthy"
        llm_configured = dependencies["llm"].configured
        semantic_configured = dependencies["semantic_search"].configured
        semantic_available = dependencies["semantic_search"].status == "healthy"

        capabilities = {
            "document_upload": _capability(
                configured=True,
                available=database_available and storage_available,
            ),
            "document_listing_and_retrieval": _capability(
                configured=True,
                available=database_available,
            ),
            "document_deletion": _capability(
                configured=True,
                available=database_available and storage_available,
            ),
            "pdf_text_extraction": _capability(
                configured=self._parser_configured,
                available=parser_available,
            ),
            "background_document_processing": _capability(
                configured=self._parser_configured,
                available=(
                    database_available and storage_available and parser_available and jobs_available
                ),
            ),
            "full_text_search": _capability(
                configured=True,
                available=database_available and search_available,
            ),
            "cited_rag_answers": _capability(
                configured=llm_configured,
                available=database_available and search_available and llm_configured,
            ),
            "ocr": _capability(supported=False, configured=False, available=False),
            "semantic_search": _capability(
                configured=semantic_configured,
                available=semantic_available,
            ),
            "hybrid_search": _capability(supported=False, configured=False, available=False),
            "document_collections": _capability(
                supported=False,
                configured=False,
                available=False,
            ),
            "multi_user_authentication": _capability(
                supported=False,
                configured=False,
                available=False,
            ),
        }
        providers = {
            "database": {
                "provider": self._settings.database_provider,
                "configured": True,
            },
            "storage": {
                "provider": self._settings.storage_provider,
                "configured": True,
            },
            "parser": {
                "provider": self._settings.parser_provider,
                "configured": self._parser_configured,
            },
            "search": {
                "provider": self._settings.search_provider,
                "configured": True,
            },
            "jobs": {
                "provider": self._settings.jobs_provider,
                "configured": True,
            },
            "llm": {
                "provider": self._settings.llm_provider,
                "configured": llm_configured,
            },
            "embedding": {
                "provider": self._settings.embedding_provider if semantic_configured else None,
                "configured": semantic_configured,
            },
            "vector_store": {
                "provider": self._settings.vector_store_provider if semantic_configured else None,
                "configured": semantic_configured,
            },
        }
        return {"version": 1, "capabilities": capabilities, "providers": providers}

    async def _llm_status(self) -> DependencyStatus:
        if self._settings.llm_provider is None:
            return DependencyStatus(
                provider=None,
                configured=False,
                status="not_configured",
                message="No LLM provider is selected.",
            )
        if not self._llm_configured:
            return DependencyStatus(
                provider=self._settings.llm_provider,
                configured=False,
                status="not_configured",
                message="The selected LLM provider has no usable environment credential.",
            )
        return DependencyStatus(
            provider=self._settings.llm_provider,
            configured=True,
            status="not_applicable",
            message="External provider reachability is not checked by this endpoint.",
        )

    async def _semantic_health(self) -> tuple[DependencyStatus, dict[str, object]]:
        if not self._settings.semantic_enabled:
            details = _empty_semantic_report(self._settings)
            return (
                DependencyStatus(
                    provider=None,
                    configured=False,
                    status="not_configured",
                    message="Semantic search is disabled.",
                ),
                details,
            )
        if self._sessions is None:
            details = _empty_semantic_report(self._settings, enabled=True)
            return (
                DependencyStatus(
                    provider=self._settings.vector_store_provider,
                    configured=True,
                    status="unhealthy",
                    message="Semantic index state is unavailable.",
                ),
                details,
            )
        try:
            details = await asyncio.wait_for(
                asyncio.to_thread(self._read_semantic_report),
                timeout=self._probe_timeout_seconds,
            )
        except TimeoutError:
            details = _empty_semantic_report(self._settings, enabled=True)
            details["message"] = "Semantic index health check timed out."
            return (
                DependencyStatus(
                    provider=self._settings.vector_store_provider,
                    configured=True,
                    status="unhealthy",
                    message="Semantic index health check timed out.",
                ),
                details,
            )
        except Exception:
            details = _empty_semantic_report(self._settings, enabled=True)
            details["message"] = _UNHEALTHY_MESSAGE
            return (
                DependencyStatus(
                    provider=self._settings.vector_store_provider,
                    configured=True,
                    status="unhealthy",
                    message=_UNHEALTHY_MESSAGE,
                ),
                details,
            )

        ready = bool(details["index_ready"])
        status: HealthState = "healthy" if ready else "unhealthy"
        message = str(details["message"])
        return (
            DependencyStatus(
                provider=details["vector_store_provider"],  # type: ignore[arg-type]
                configured=True,
                status=status,
                message=message,
            ),
            details,
        )

    def _read_semantic_report(self) -> dict[str, object]:
        if self._sessions is None:
            raise RuntimeError("semantic session factory is not available")
        with self._sessions() as session:
            state = session.get(SemanticIndexState, 1)
            active = (
                session.get(EmbeddingGenerationRow, state.active_generation_id)
                if state is not None and state.active_generation_id is not None
                else None
            )
            managed_ids = (
                tuple(
                    generation_id
                    for generation_id in (
                        state.active_generation_id,
                        state.staging_generation_id,
                        state.rollback_generation_id,
                    )
                    if generation_id is not None
                )
                if state is not None
                else ()
            )
            pending_index = self._count_rows(
                session,
                EmbeddingIndexJob,
                EmbeddingIndexJob.status.in_(("queued", "processing")),
                managed_ids,
            )
            failed_index = self._count_rows(
                session,
                EmbeddingIndexJob,
                EmbeddingIndexJob.status == "failed",
                managed_ids,
            )
            pending_cleanup = int(
                session.scalar(
                    select(func.count())
                    .select_from(EmbeddingCleanupOutbox)
                    .where(EmbeddingCleanupOutbox.status.in_(("queued", "processing")))
                )
                or 0
            )
            failed_cleanup = int(
                session.scalar(
                    select(func.count())
                    .select_from(EmbeddingCleanupOutbox)
                    .where(EmbeddingCleanupOutbox.status == "failed")
                )
                or 0
            )
            active_ready = active is not None and active.state == "active"
            expected_count = active.expected_page_count if active is not None else 0
            indexed_count = active.indexed_page_count if active is not None else 0
            identity = (
                EmbeddingIdentity(
                    provider=active.embedding_provider,
                    model=active.embedding_model,
                    dimension=active.embedding_dimension,
                    normalization=active.normalization,
                    preprocessing_version=active.preprocessing_version,
                    endpoint=active.embedding_endpoint,
                    device=active.embedding_device,
                )
                if active is not None
                else _configured_embedding_identity(self._settings)
            )
            vector_provider = (
                active.vector_store_provider
                if active is not None
                else self._settings.vector_store_provider
            )
            generation = _to_generation(active) if active is not None else None

        embedding_available: bool | None = None
        vector_store_available: bool | None = None
        if self._semantic_providers is not None and identity is not None:
            embedding_available = self._semantic_providers.embedding(identity).check_available()
            if generation is not None:
                vector_store_available = self._semantic_providers.vector_store(
                    generation
                ).check_available()
        ready = bool(
            active_ready
            and pending_index == 0
            and failed_index == 0
            and pending_cleanup == 0
            and failed_cleanup == 0
            and embedding_available is True
            and vector_store_available is True
        )
        if not active_ready:
            message = "No active semantic index generation is ready."
        elif pending_index or pending_cleanup:
            message = "Semantic indexing or vector cleanup work is pending."
        elif failed_index or failed_cleanup:
            message = "Semantic indexing or vector cleanup has failed work."
        elif embedding_available is False or vector_store_available is False:
            message = "A configured embedding or vector-store provider is unavailable."
        else:
            message = "Active semantic index and configured providers are ready."
        return {
            "enabled": True,
            "embedding_provider": identity.provider,
            "embedding_model": identity.model,
            "embedding_dimension": identity.dimension,
            "embedding_available": embedding_available,
            "vector_store_provider": vector_provider,
            "vector_store_available": vector_store_available,
            "index_ready": ready,
            "expected_page_count": expected_count,
            "indexed_page_count": indexed_count,
            "pending_index_jobs": pending_index,
            "failed_index_jobs": failed_index,
            "pending_cleanup_jobs": pending_cleanup,
            "failed_cleanup_jobs": failed_cleanup,
            "message": message,
        }

    @staticmethod
    def _count_rows(session, model, status_clause, generation_ids: tuple[str, ...]) -> int:
        if not generation_ids:
            return 0
        return int(
            session.scalar(
                select(func.count())
                .select_from(model)
                .where(model.generation_id.in_(generation_ids), status_clause)
            )
            or 0
        )

    def _check_database(self) -> bool:
        self._database.check_connection()
        return self._database.check_application_schema()

    async def _probe(
        self,
        provider: str,
        configured: bool,
        check: Callable[[], object],
        *,
        not_configured_message: str = "Provider is not configured.",
    ) -> DependencyStatus:
        if not configured:
            return DependencyStatus(
                provider=provider,
                configured=False,
                status="not_configured",
                message=not_configured_message,
            )
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(check),
                timeout=self._probe_timeout_seconds,
            )
        except TimeoutError:
            return DependencyStatus(
                provider=provider,
                configured=True,
                status="unhealthy",
                message="Dependency check timed out.",
            )
        except Exception:
            return DependencyStatus(
                provider=provider,
                configured=True,
                status="unhealthy",
                message=_UNHEALTHY_MESSAGE,
            )
        if result is False:
            return DependencyStatus(
                provider=provider,
                configured=True,
                status="unhealthy",
                message=_UNHEALTHY_MESSAGE,
            )
        return DependencyStatus(
            provider=provider,
            configured=True,
            status="healthy",
            message=_HEALTHY_MESSAGE,
        )


def _capability(
    *,
    supported: bool = True,
    configured: bool,
    available: bool,
) -> dict[str, bool]:
    return {
        "supported": supported,
        "configured": configured,
        "available": available,
    }


def _configured_embedding_identity(settings: Settings) -> EmbeddingIdentity | None:
    if settings.embedding_model is None or settings.embedding_dimension is None:
        return None
    return EmbeddingIdentity(
        provider=settings.embedding_provider,
        model=settings.embedding_model,
        dimension=settings.embedding_dimension,
        endpoint=(
            settings.ollama_url.rstrip("/") if settings.embedding_provider == "ollama" else None
        ),
        device=(
            settings.embedding_device
            if settings.embedding_provider == "sentence-transformers"
            else None
        ),
    )


def _empty_semantic_report(
    settings: Settings,
    *,
    enabled: bool = False,
) -> dict[str, object]:
    return {
        "enabled": enabled,
        "embedding_provider": settings.embedding_provider if enabled else None,
        "embedding_model": settings.embedding_model if enabled else None,
        "embedding_dimension": settings.embedding_dimension if enabled else None,
        "embedding_available": None,
        "vector_store_provider": settings.vector_store_provider if enabled else None,
        "vector_store_available": None,
        "index_ready": False,
        "expected_page_count": 0,
        "indexed_page_count": 0,
        "pending_index_jobs": 0,
        "failed_index_jobs": 0,
        "pending_cleanup_jobs": 0,
        "failed_cleanup_jobs": 0,
        "message": (
            "Semantic search is disabled."
            if not enabled
            else "Semantic index state is unavailable."
        ),
    }
