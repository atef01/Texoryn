"""PostgreSQL-native full-text search over completed document pages."""

import re
import uuid
from dataclasses import dataclass

from sqlalchemy import String, bindparam, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.search.contracts import (
    RankingMetadata,
    SearchAdapter,
    SearchCapabilities,
    SearchPage,
    SearchQueryError,
    SearchResult,
    SearchServiceError,
)
from app.search.service import (
    _MAX_PAGE,
    _MAX_PAGE_SIZE,
    _SNIPPET_MAX_CHARS,
    _as_utc_datetime,
    _compile_query,
    _normalize_document_id,
    _safe_html_snippet,
)

_TOKENS = re.compile(r'"(?:[^"]|"")*"\*?|AND|OR')
_COUNT_SQL = text(
    """
    SELECT count(*)
    FROM document_pages AS p
    JOIN documents AS d ON d.id = p.document_id
    WHERE p.search_vector @@ websearch_to_tsquery('simple', :query)
      AND d.status = 'completed'
      AND (:document_id IS NULL OR d.id = :document_id)
    """
).bindparams(bindparam("document_id", type_=String(32)))
_RESULTS_SQL = text(
    """
    SELECT
        d.id AS document_id,
        d.original_filename AS original_filename,
        d.created_at AS document_created_at,
        p.page_number AS page_number,
        CASE
            WHEN :page_text_max_chars > 0 THEN substr(p.text, 1, :page_text_max_chars)
            ELSE ''
        END AS page_text,
        p.language AS language,
        p.extractor AS extractor,
        substr(
            ts_headline(
                'simple',
                p.text,
                websearch_to_tsquery('simple', :query),
                :headline_options
            ),
            1,
            :snippet_max_chars
        ) AS raw_snippet,
        ts_rank_cd(
            p.search_vector,
            websearch_to_tsquery('simple', :query)
        ) AS score
    FROM document_pages AS p
    JOIN documents AS d ON d.id = p.document_id
    WHERE p.search_vector @@ websearch_to_tsquery('simple', :query)
      AND d.status = 'completed'
      AND (:document_id IS NULL OR d.id = :document_id)
    ORDER BY score DESC, d.id ASC, p.page_number ASC
    LIMIT :limit OFFSET :offset
    """
).bindparams(bindparam("document_id", type_=String(32)))


@dataclass(frozen=True, slots=True)
class _SearchOptions:
    query: str
    document_id: str | None
    page: int
    page_size: int
    page_text_max_chars: int


class PostgreSQLSearchService(SearchAdapter):
    """Search completed page records using PostgreSQL ``tsvector`` and GIN."""

    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    @property
    def capabilities(self) -> SearchCapabilities:
        return SearchCapabilities(
            provider="postgresql_fts",
            ranking_method="ts_rank_cd",
            ranking_higher_is_better=True,
            supports_prefix_queries=False,
            query_operators=("AND", "OR"),
            language_configuration="PostgreSQL simple configuration",
        )

    def check_available(self) -> bool:
        """Check the text-search configuration, vector column, and GIN index read-only."""
        try:
            with self._sessions() as session:
                session.execute(text("SET LOCAL statement_timeout = 500"))
                session.execute(
                    text(
                        "SELECT search_vector @@ plainto_tsquery('simple', :probe) "
                        "FROM document_pages WHERE false"
                    ),
                    {"probe": "texorynhealthprobe"},
                )
                index_exists = session.execute(
                    text("SELECT to_regclass('ix_document_pages_search_vector') IS NOT NULL")
                ).scalar_one()
                session.execute(
                    text("SELECT plainto_tsquery('simple', :probe)"),
                    {"probe": "texorynhealthprobe"},
                )
                return bool(index_exists)
        except SQLAlchemyError:
            return False

    def search(
        self,
        query: str,
        *,
        page: int = 1,
        page_size: int = 20,
        document_id: str | None = None,
        page_text_max_chars: int = 0,
    ) -> SearchPage:
        options = _validate_options(
            query,
            page=page,
            page_size=page_size,
            document_id=document_id,
            page_text_max_chars=page_text_max_chars,
        )
        offset = (options.page - 1) * options.page_size
        marker = uuid.uuid4().hex.upper()
        start_marker = f"__TX{marker}S__"
        end_marker = f"__TX{marker}E__"
        parameters = {
            "query": options.query,
            "document_id": options.document_id,
        }

        try:
            with self._sessions() as session:
                total = session.execute(_COUNT_SQL, parameters).scalar_one()
                rows = session.execute(
                    _RESULTS_SQL,
                    {
                        **parameters,
                        "headline_options": (
                            f"StartSel={start_marker}, StopSel={end_marker}, "
                            "MaxFragments=1, MinWords=5, MaxWords=20"
                        ),
                        "snippet_max_chars": _SNIPPET_MAX_CHARS,
                        "page_text_max_chars": options.page_text_max_chars,
                        "limit": options.page_size,
                        "offset": offset,
                    },
                ).mappings()
                results = tuple(
                    SearchResult(
                        document_id=row["document_id"],
                        original_filename=row["original_filename"],
                        page_number=row["page_number"],
                        page_text=row["page_text"],
                        snippet=_safe_html_snippet(
                            row["raw_snippet"],
                            start_marker=start_marker,
                            end_marker=end_marker,
                        ),
                        score=float(row["score"]),
                        language=row["language"],
                        extractor=row["extractor"],
                        document_created_at=_as_utc_datetime(row["document_created_at"]),
                        ranking=RankingMetadata(method="ts_rank_cd", higher_is_better=True),
                    )
                    for row in rows
                )
        except SQLAlchemyError:
            raise SearchServiceError("search storage is unavailable") from None

        return SearchPage(
            query=query,
            total=total,
            page=options.page,
            page_size=options.page_size,
            results=results,
        )


def _validate_options(
    query: str,
    *,
    page: int,
    page_size: int,
    document_id: str | None,
    page_text_max_chars: int,
) -> _SearchOptions:
    compiled = _compile_query(query)
    tokens = _TOKENS.findall(compiled)
    if any(token.endswith("*") for token in tokens):
        raise SearchQueryError(
            "unsupported_search_syntax",
            "PostgreSQL search does not support prefix queries; use complete terms.",
        )
    websearch_query = " ".join(token for token in tokens if token != "AND")

    if type(page) is not int or not 1 <= page <= _MAX_PAGE:
        raise SearchQueryError("invalid_pagination", "page must be between 1 and 1000000.")
    if type(page_size) is not int or not 1 <= page_size <= _MAX_PAGE_SIZE:
        raise SearchQueryError("invalid_pagination", "page_size must be between 1 and 100.")
    if type(page_text_max_chars) is not int or not 0 <= page_text_max_chars <= 12001:
        raise SearchQueryError(
            "invalid_page_text_limit",
            "page_text_max_chars must be between 0 and 12001.",
        )
    return _SearchOptions(
        query=websearch_query,
        document_id=_normalize_document_id(document_id),
        page=page,
        page_size=page_size,
        page_text_max_chars=page_text_max_chars,
    )
