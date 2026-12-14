"""Provider-independent orchestration for lexical retrieval."""

from app.search.contracts import (
    SearchAdapter,
    SearchCapabilities,
    SearchPage,
    SearchProvider,
    SearchRequest,
    SearchServiceError,
    SemanticRetrieval,
)


class SearchOrchestrator(SearchProvider):
    """Translate a typed retrieval request into the selected lexical adapter call."""

    def __init__(
        self,
        adapter: SearchAdapter,
        semantic: SemanticRetrieval | None = None,
    ) -> None:
        self._adapter = adapter
        self._semantic = semantic

    @property
    def capabilities(self) -> SearchCapabilities:
        return self._adapter.capabilities

    def check_available(self) -> bool:
        return self._adapter.check_available()

    def retrieve(self, request: SearchRequest) -> SearchPage:
        if request.mode != "lexical":
            raise SearchServiceError("semantic retrieval must use the asynchronous search path")
        return self._adapter.search(
            request.query,
            page=request.pagination.page,
            page_size=request.pagination.page_size,
            document_id=request.filters.document_id,
            page_text_max_chars=request.page_text_max_chars,
        )

    async def retrieve_semantic(self, request: SearchRequest) -> SearchPage:
        if request.mode != "semantic":
            raise SearchServiceError("semantic retrieval requires mode=semantic")
        if self._semantic is None:
            raise SearchServiceError("semantic search is not configured")
        return await self._semantic.retrieve(request)
