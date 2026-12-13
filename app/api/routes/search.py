"""Full-text document search endpoint."""

from typing import Annotated

from fastapi import APIRouter, Query, Request

from app.api.errors import APIError
from app.api.schemas import SearchData, SearchResponse, SearchResultMetadata
from app.search.service import SearchQueryError, SearchService, SearchServiceError

router = APIRouter(prefix="/api/v1/search", tags=["search"])


def _service(request: Request) -> SearchService:
    return request.app.state.search_service


@router.get("", response_model=SearchResponse)
def search_documents(
    request: Request,
    q: Annotated[str, Query(min_length=1, max_length=256)],
    page: Annotated[int, Query(ge=1, le=1_000_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    document_id: Annotated[str | None, Query(max_length=36)] = None,
) -> SearchResponse:
    try:
        result = _service(request).search(
            q,
            page=page,
            page_size=page_size,
            document_id=document_id,
        )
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
