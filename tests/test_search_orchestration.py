"""Provider-independent search request and orchestration contract tests."""

from datetime import UTC, datetime

import pytest

from app.search.contracts import (
    PaginationMetadata,
    PaginationRequest,
    RankingMetadata,
    SearchCapabilities,
    SearchFilters,
    SearchPage,
    SearchQueryError,
    SearchRequest,
    SearchResult,
)
from app.search.orchestrator import SearchOrchestrator

_CAPABILITIES = SearchCapabilities(
    provider="test",
    ranking_method="test_rank",
    ranking_higher_is_better=True,
    supports_prefix_queries=False,
    query_operators=("AND", "OR"),
    language_configuration="test configuration",
)


class _Adapter:
    capabilities = _CAPABILITIES

    def __init__(self) -> None:
        self.request: tuple[str, int, int, str | None, int] | None = None
        self.failure: Exception | None = None

    def check_available(self) -> bool:
        return True

    def search(
        self,
        query: str,
        *,
        page: int = 1,
        page_size: int = 20,
        document_id: str | None = None,
        page_text_max_chars: int = 0,
    ) -> SearchPage:
        if self.failure is not None:
            raise self.failure
        self.request = (query, page, page_size, document_id, page_text_max_chars)
        result = SearchResult(
            document_id="document",
            original_filename="source.pdf",
            page_number=2,
            page_text="retrieved evidence",
            snippet="<mark>retrieved</mark> evidence",
            score=0.75,
            language="en",
            extractor="text_layer",
            document_created_at=datetime.now(UTC),
            ranking=RankingMetadata(method="test_rank", higher_is_better=True),
        )
        return SearchPage(query, 3, page, page_size, (result,))


def test_search_request_defaults_are_independent_and_pagination_is_typed() -> None:
    first = SearchRequest("term")
    second = SearchRequest("another")

    assert first.filters == SearchFilters()
    assert first.pagination == PaginationRequest()
    assert second.filters == SearchFilters()
    assert first.pagination is not second.pagination
    metadata = PaginationMetadata(page=2, page_size=2, total=5)
    assert metadata.has_next
    assert not PaginationMetadata(page=3, page_size=2, total=5).has_next


def test_orchestrator_maps_typed_request_and_preserves_ranking_contract() -> None:
    adapter = _Adapter()
    orchestrator = SearchOrchestrator(adapter)
    request = SearchRequest(
        query='"quoted phrase"',
        filters=SearchFilters(document_id="document-id"),
        pagination=PaginationRequest(page=2, page_size=7),
        page_text_max_chars=1201,
    )

    result = orchestrator.retrieve(request)

    assert adapter.request == ('"quoted phrase"', 2, 7, "document-id", 1201)
    assert result.pagination == PaginationMetadata(page=2, page_size=7, total=3)
    assert result.results[0].ranking == RankingMetadata(
        method="test_rank",
        higher_is_better=True,
    )
    assert orchestrator.capabilities == _CAPABILITIES
    assert orchestrator.check_available()


def test_orchestrator_preserves_adapter_query_validation_errors() -> None:
    adapter = _Adapter()
    adapter.failure = SearchQueryError("unsupported_search_syntax", "unsupported")

    with pytest.raises(SearchQueryError, match="unsupported"):
        SearchOrchestrator(adapter).retrieve(SearchRequest("term"))
