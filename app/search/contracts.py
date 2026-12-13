"""Application-facing lexical-search contract and result models."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable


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


@dataclass(frozen=True, slots=True)
class SearchPage:
    query: str
    total: int
    page: int
    page_size: int
    results: tuple[SearchResult, ...]


@runtime_checkable
class SearchProvider(Protocol):
    """Search completed-document pages with bounded filtering and pagination."""

    def check_available(self) -> bool: ...

    def search(
        self,
        query: str,
        *,
        page: int = 1,
        page_size: int = 20,
        document_id: str | None = None,
        page_text_max_chars: int = 0,
    ) -> SearchPage: ...
