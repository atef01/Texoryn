"""Bounded health checks and sanitized runtime capability discovery."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from app.core.config import Settings
from app.ingestion.contracts import ProcessingJobProvider
from app.parsers.contracts import ParserProvider
from app.persistence.contracts import DatabaseProvider
from app.search.contracts import SearchProvider
from app.storage.contracts import DocumentStorage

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
        probe_timeout_seconds: float = 0.75,
    ) -> None:
        self._settings = settings
        self._database = database
        self._storage = storage
        self._parser = parser
        self._search = search
        self._jobs = jobs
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
        parser_status, llm_status = await asyncio.gather(
            self._probe(
                self._settings.parser_provider,
                self._parser_configured,
                self._parser.check_available,
                not_configured_message="Parser executable and PDFium paths are not configured.",
            ),
            self._llm_status(),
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
            "semantic_search": _capability(supported=False, configured=False, available=False),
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
