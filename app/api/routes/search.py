"""Full-text document search endpoint."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from starlette.concurrency import run_in_threadpool

from app.api.dependencies import get_search_provider
from app.api.errors import APIError
from app.api.schemas import SearchData, SearchResponse, SearchResultMetadata
from app.search.contracts import (
    PaginationRequest,
    SearchFilters,
    SearchProvider,
    SearchQueryError,
    SearchRequest,
    SearchServiceError,
)

router = APIRouter(prefix="/api/v1/search", tags=["search"])


@router.get("", response_model=SearchResponse)
async def search_documents(
    search: Annotated[SearchProvider, Depends(get_search_provider)],
    q: Annotated[str, Query(min_length=1, max_length=256)],
    page: Annotated[int, Query(ge=1, le=1_000_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    document_id: Annotated[str | None, Query(max_length=36)] = None,
    mode: Annotated[str, Query(pattern="^(lexical|semantic)$")] = "lexical",
) -> SearchResponse:
    try:
        request = SearchRequest(
            query=q,
            filters=SearchFilters(document_id=document_id),
            pagination=PaginationRequest(page=page, page_size=page_size),
            mode=mode,
        )
        if mode == "semantic":
            semantic_retrieve = getattr(search, "retrieve_semantic", None)
            if semantic_retrieve is None:
                raise SearchServiceError("semantic search is not configured")
            result = await semantic_retrieve(request)
        else:
            result = await run_in_threadpool(search.retrieve, request)
    except SearchQueryError as exc:
        raise APIError(422, exc.code, str(exc)) from None
    except SearchServiceError:
        raise APIError(
            503,
            "search_unavailable",
            "Document search is temporarily unavailable.",
        ) from None
    return SearchResponse(
        data=SearchData(
            query=result.query,
            total=result.total,
            page=result.page,
            page_size=result.page_size,
            results=[
                SearchResultMetadata(
                    document_id=match.document_id,
                    original_filename=match.original_filename,
                    page_number=match.page_number,
                    snippet=match.snippet,
                    relevance_score=match.score,
                    language=match.language,
                    extractor=match.extractor,
                    document_created_at=match.document_created_at,
                )
                for match in result.results
            ],
        )
    )
