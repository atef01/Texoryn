"""Provider-independent orchestration for lexical retrieval."""

from app.search.contracts import (
    SearchAdapter,
    SearchCapabilities,
    SearchPage,
    SearchProvider,
    SearchRequest,
)


class SearchOrchestrator(SearchProvider):
    """Translate a typed retrieval request into the selected lexical adapter call."""

    def __init__(self, adapter: SearchAdapter) -> None:
        self._adapter = adapter

    @property
    def capabilities(self) -> SearchCapabilities:
        return self._adapter.capabilities

    def check_available(self) -> bool:
        return self._adapter.check_available()

    def retrieve(self, request: SearchRequest) -> SearchPage:
        return self._adapter.search(
            request.query,
            page=request.pagination.page,
            page_size=request.pagination.page_size,
            document_id=request.filters.document_id,
            page_text_max_chars=request.page_text_max_chars,
        )
