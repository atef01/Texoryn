"""Provider-independent retrieval contracts and lexical-search adapter protocol."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

SearchMode = Literal["lexical", "semantic"]


@dataclass(frozen=True, slots=True)
class SearchFilters:
    document_id: str | None = None


@dataclass(frozen=True, slots=True)
class PaginationRequest:
    page: int = 1
    page_size: int = 20


@dataclass(frozen=True, slots=True)
class SearchRequest:
    query: str
    filters: SearchFilters = field(default_factory=SearchFilters)
    pagination: PaginationRequest = field(default_factory=PaginationRequest)
    page_text_max_chars: int = 0
    mode: SearchMode = "lexical"


@dataclass(frozen=True, slots=True)
class PaginationMetadata:
    page: int
    page_size: int
    total: int

    @property
    def has_next(self) -> bool:
        return self.page * self.page_size < self.total


@dataclass(frozen=True, slots=True)
class RankingMetadata:
    method: str
    higher_is_better: bool


@dataclass(frozen=True, slots=True)
class SearchCapabilities:
    provider: str
    ranking_method: str
    ranking_higher_is_better: bool
    supports_prefix_queries: bool
    query_operators: tuple[str, ...]
    language_configuration: str


class SearchQueryError(ValueError):
    """A search query or pagination input is invalid."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class SearchServiceError(RuntimeError):
    """A safe search backend failure."""


@dataclass(frozen=True, slots=True)
class SearchResult:
    document_id: str
    original_filename: str
    page_number: int
    page_text: str
    snippet: str
    score: float
    language: str
    extractor: str
    document_created_at: datetime
    ranking: RankingMetadata | None = None


@dataclass(frozen=True, slots=True)
class SearchPage:
    query: str
    total: int
    page: int
    page_size: int
    results: tuple[SearchResult, ...]

    @property
    def pagination(self) -> PaginationMetadata:
        return PaginationMetadata(
            page=self.page,
            page_size=self.page_size,
            total=self.total,
        )


@runtime_checkable
class SearchAdapter(Protocol):
    """Execute a lexical query in one database-specific search index."""

    def check_available(self) -> bool: ...

    @property
    def capabilities(self) -> SearchCapabilities: ...

    def search(
        self,
        query: str,
        *,
        page: int = 1,
        page_size: int = 20,
        document_id: str | None = None,
        page_text_max_chars: int = 0,
    ) -> SearchPage: ...


@runtime_checkable
class SearchProvider(Protocol):
    """Orchestrate retrieval using provider-independent request and result types."""

    def check_available(self) -> bool: ...

    @property
    def capabilities(self) -> SearchCapabilities: ...

    def retrieve(self, request: SearchRequest) -> SearchPage: ...


@runtime_checkable
class SemanticRetrieval(Protocol):
    """Optional asynchronous semantic retrieval strategy."""

    async def retrieve(self, request: SearchRequest) -> SearchPage: ...
