"""Opt-in semantic retrieval mapped back to current persisted page evidence."""

import math
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from app.core.config import Settings
from app.embeddings.contracts import EmbeddingProviderError
from app.embeddings.generations import _to_generation
from app.embeddings.indexing import page_content_fingerprint
from app.embeddings.providers import SemanticProviders
from app.search.contracts import (
    RankingMetadata,
    SearchPage,
    SearchQueryError,
    SearchRequest,
    SearchResult,
    SearchServiceError,
)
from app.storage.models import Document, DocumentPage, EmbeddingGenerationRow, SemanticIndexState
from app.vectorstores.contracts import VectorStoreError


class SemanticSearchService:
    """Generate a query vector and resolve only current, completed-page matches."""

    def __init__(
        self,
        settings: Settings,
        sessions: sessionmaker[Session],
        providers: SemanticProviders,
    ) -> None:
        self._settings = settings
        self._sessions = sessions
        self._providers = providers

    async def retrieve(self, request: SearchRequest) -> SearchPage:
        query = _validate_request(request)
        if not self._settings.semantic_enabled:
            raise SearchServiceError("semantic search is disabled")
        try:
            generation = await run_in_threadpool(self._active_generation)
            if generation is None:
                raise SearchServiceError("semantic search has no active generation")
            provider = self._providers.embedding(generation.identity)
            vector = await provider.embed_query(query)
            matches = await run_in_threadpool(
                self._providers.vector_store(generation).search,
                generation,
                vector,
                limit=request.pagination.page_size,
                document_id=_normalize_document_id(request.filters.document_id),
            )
            results = await run_in_threadpool(
                self._map_current_matches,
                generation.identity.preprocessing_version,
                matches,
                request.page_text_max_chars,
            )
        except SearchServiceError:
            raise
        except SearchQueryError:
            raise
        except (EmbeddingProviderError, VectorStoreError):
            raise SearchServiceError("semantic retrieval is temporarily unavailable") from None
        except Exception:
            raise SearchServiceError("semantic retrieval is temporarily unavailable") from None
        return SearchPage(
            query=query,
            total=len(results),
            page=1,
            page_size=request.pagination.page_size,
            results=results,
        )

    def _active_generation(self):
        with self._sessions() as session:
            state = session.get(SemanticIndexState, 1)
            if state is None or state.active_generation_id is None:
                return None
            row = session.get(EmbeddingGenerationRow, state.active_generation_id)
            if row is None or row.state != "active":
                return None
            return _to_generation(row)

    def _map_current_matches(
        self,
        preprocessing_version: int,
        matches: Sequence,
        page_text_max_chars: int,
    ) -> tuple[SearchResult, ...]:
        if not matches:
            return ()
        page_ids = tuple(match.page_id for match in matches)
        with self._sessions() as session:
            rows = session.execute(
                select(DocumentPage, Document)
                .join(Document, Document.id == DocumentPage.document_id)
                .where(
                    DocumentPage.id.in_(page_ids),
                    Document.status == "completed",
                )
            ).all()
        current = {page.id: (page, document) for page, document in rows}
        results: list[SearchResult] = []
        for match in matches:
            record = current.get(match.page_id)
            if record is None:
                continue
            page, document = record
            fingerprint = page_content_fingerprint(page.text_norm, preprocessing_version)
            if fingerprint != match.content_fingerprint:
                continue
            if not math.isfinite(match.similarity):
                continue
            page_text = page.text[:page_text_max_chars] if page_text_max_chars else ""
            snippet = page.text_norm[:1024]
            results.append(
                SearchResult(
                    document_id=document.id,
                    original_filename=document.original_filename,
                    page_number=page.page_number,
                    page_text=page_text,
                    snippet=snippet,
                    score=match.similarity,
                    language=page.language,
                    extractor=page.extractor,
                    document_created_at=document.created_at,
                    ranking=RankingMetadata(
                        method="cosine_similarity",
                        higher_is_better=True,
                    ),
                )
            )
        return tuple(results)


def _validate_request(request: SearchRequest) -> str:
    query = request.query
    if not isinstance(query, str) or not query.strip():
        raise SearchQueryError("invalid_search_query", "q must contain a search term.")
    if len(query) > 2000 or "\x00" in query:
        raise SearchQueryError(
            "invalid_search_query",
            "Semantic query must be at most 2000 characters and contain no NUL characters.",
        )
    if type(request.pagination.page) is not int or request.pagination.page != 1:
        raise SearchQueryError(
            "invalid_pagination",
            "Semantic retrieval returns one bounded result page; page must be 1.",
        )
    if (
        type(request.pagination.page_size) is not int
        or not 1 <= request.pagination.page_size <= 100
    ):
        raise SearchQueryError("invalid_pagination", "page_size must be between 1 and 100.")
    if (
        type(request.page_text_max_chars) is not int
        or not 0 <= request.page_text_max_chars <= 12001
    ):
        raise SearchQueryError(
            "invalid_page_text_limit",
            "page_text_max_chars must be between 0 and 12001.",
        )
    _normalize_document_id(request.filters.document_id)
    return query.strip()


def _normalize_document_id(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        identifier = UUID(value)
    except (TypeError, ValueError, AttributeError):
        raise SearchQueryError("invalid_document_id", "document_id must be a UUID.") from None
    return identifier.hex
