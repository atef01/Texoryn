"""Parameterized search over the existing SQLite FTS5 page index."""

import html
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import text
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

_MAX_QUERY_LENGTH = 256
_MAX_PAGE = 1_000_000
_MAX_PAGE_SIZE = 100
_SNIPPET_MAX_CHARS = 1024
_COUNT_SQL = text(
    """
    SELECT count(*)
    FROM document_pages_fts
    JOIN document_pages AS p ON p.rowid = document_pages_fts.rowid
    JOIN documents AS d ON d.id = p.document_id
    WHERE document_pages_fts MATCH :match_expr
      AND d.status = 'completed'
      AND (:document_id IS NULL OR d.id = :document_id)
    """
)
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
            snippet(
                document_pages_fts,
                0,
                :start_marker,
                :end_marker,
                '...',
                20
            ),
            1,
            :snippet_max_chars
        ) AS raw_snippet,
        bm25(document_pages_fts, 1.0, 0.0) AS score
    FROM document_pages_fts
    JOIN document_pages AS p ON p.rowid = document_pages_fts.rowid
    JOIN documents AS d ON d.id = p.document_id
    WHERE document_pages_fts MATCH :match_expr
      AND d.status = 'completed'
      AND (:document_id IS NULL OR d.id = :document_id)
    ORDER BY score ASC, d.id ASC, p.page_number ASC
    LIMIT :limit OFFSET :offset
    """
)


@dataclass(frozen=True, slots=True)
class _Token:
    kind: str
    expression: str


class SearchService(SearchAdapter):
    """Search completed page records using FTS5 BM25 and bounded pagination."""

    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    @property
    def capabilities(self) -> SearchCapabilities:
        return SearchCapabilities(
            provider="sqlite_fts",
            ranking_method="bm25",
            ranking_higher_is_better=False,
            supports_prefix_queries=True,
            query_operators=("AND", "OR"),
            language_configuration="FTS5 unicode61 tokenizer",
        )

    def check_available(self) -> bool:
        """Validate FTS5 with a read-only query that cannot return document text."""
        try:
            with self._sessions() as session:
                session.execute(
                    text(
                        "SELECT rowid FROM document_pages_fts "
                        "WHERE document_pages_fts MATCH :query LIMIT 1"
                    ),
                    {"query": "texorynhealthprobe"},
                )
        except SQLAlchemyError:
            return False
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
        match_expr = _compile_query(query)
        if type(page) is not int or not 1 <= page <= _MAX_PAGE:
            raise SearchQueryError("invalid_pagination", "page must be between 1 and 1000000.")
        if type(page_size) is not int or not 1 <= page_size <= _MAX_PAGE_SIZE:
            raise SearchQueryError("invalid_pagination", "page_size must be between 1 and 100.")
        if type(page_text_max_chars) is not int or not 0 <= page_text_max_chars <= 12001:
            raise SearchQueryError(
                "invalid_page_text_limit",
                "page_text_max_chars must be between 0 and 12001.",
            )
        normalized_document_id = _normalize_document_id(document_id)
        offset = (page - 1) * page_size
        markers = uuid4().hex
        start_marker = f"__TX{markers}S__"
        end_marker = f"__TX{markers}E__"
        parameters = {"match_expr": match_expr, "document_id": normalized_document_id}

        try:
            with self._sessions() as session:
                total = session.execute(_COUNT_SQL, parameters).scalar_one()
                rows = session.execute(
                    _RESULTS_SQL,
                    {
                        **parameters,
                        "start_marker": start_marker,
                        "end_marker": end_marker,
                        "snippet_max_chars": _SNIPPET_MAX_CHARS,
                        "page_text_max_chars": page_text_max_chars,
                        "limit": page_size,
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
                        ranking=RankingMetadata(method="bm25", higher_is_better=False),
                    )
                    for row in rows
                )
        except SQLAlchemyError:
            raise SearchServiceError("search storage is unavailable") from None

        return SearchPage(
            query=query,
            total=total,
            page=page,
            page_size=page_size,
            results=results,
        )


def _compile_query(query: str) -> str:
    if not isinstance(query, str) or not query.strip():
        raise SearchQueryError("invalid_search_query", "q must contain a search term.")
    if len(query) > _MAX_QUERY_LENGTH:
        raise SearchQueryError(
            "invalid_search_query",
            f"q must be at most {_MAX_QUERY_LENGTH} characters.",
        )
    if "\x00" in query:
        raise SearchQueryError("invalid_search_query", "q contains unsupported characters.")

    tokens: list[_Token] = []
    index = 0
    while index < len(query):
        previous_index = index
        while index < len(query) and query[index].isspace():
            index += 1
        if index == len(query):
            break
        if tokens and previous_index == index:
            raise SearchQueryError(
                "invalid_search_query",
                "Separate query terms and operators with whitespace.",
            )

        if query[index] == '"':
            phrase, index = _read_phrase(query, index)
            escaped_phrase = phrase.replace('"', '""')
            tokens.append(_Token("operand", f'"{escaped_phrase}"'))
            continue

        start = index
        while index < len(query) and not query[index].isspace() and query[index] != '"':
            index += 1
        raw_token = query[start:index]
        upper_token = raw_token.upper()
        if upper_token in {"AND", "OR"}:
            tokens.append(_Token(upper_token, ""))
            continue
        if upper_token in {"NOT", "NEAR"}:
            raise SearchQueryError(
                "unsupported_search_syntax",
                "NOT and NEAR operators are not supported; quote them to search literally.",
            )

        is_prefix = raw_token.endswith("*")
        term = raw_token[:-1] if is_prefix else raw_token
        if not term or not term[0].isalnum() or any(not _is_term_character(char) for char in term):
            raise SearchQueryError(
                "unsupported_search_syntax",
                "Use simple terms, quoted phrases, AND/OR, or a trailing * prefix.",
            )
        tokens.append(_Token("operand", f'"{term}"' + ("*" if is_prefix else "")))

    if not tokens:
        raise SearchQueryError("invalid_search_query", "q must contain a search term.")

    expression: list[str] = []
    expecting_operand = True
    for token in tokens:
        if token.kind in {"AND", "OR"}:
            if expecting_operand:
                raise SearchQueryError(
                    "invalid_search_query",
                    "AND and OR must appear between search terms.",
                )
            expression.append(token.kind)
            expecting_operand = True
        else:
            if not expecting_operand:
                expression.append("AND")
            expression.append(token.expression)
            expecting_operand = False
    if expecting_operand:
        raise SearchQueryError(
            "invalid_search_query",
            "A query cannot end with AND or OR.",
        )
    return " ".join(expression)


def _read_phrase(query: str, start: int) -> tuple[str, int]:
    index = start + 1
    phrase: list[str] = []
    while index < len(query):
        char = query[index]
        if char == '"':
            if index + 1 < len(query) and query[index + 1] == '"':
                phrase.append('"')
                index += 2
                continue
            if not any(value.isalnum() for value in phrase):
                raise SearchQueryError(
                    "invalid_search_query",
                    "Quoted phrases must contain at least one letter or number.",
                )
            return "".join(phrase), index + 1
        phrase.append(char)
        index += 1
    raise SearchQueryError("invalid_search_query", "Quoted phrase is missing its closing quote.")


def _is_term_character(char: str) -> bool:
    return char.isalnum() or char == "_" or unicodedata.category(char).startswith("M")


def _normalize_document_id(document_id: str | None) -> str | None:
    if document_id is None:
        return None
    if not isinstance(document_id, str):
        raise SearchQueryError("invalid_document_id", "document_id must be a UUID.")
    try:
        parsed = UUID(document_id)
    except (TypeError, ValueError, AttributeError):
        raise SearchQueryError("invalid_document_id", "document_id must be a UUID.") from None
    if document_id.lower() not in {parsed.hex, str(parsed)}:
        raise SearchQueryError("invalid_document_id", "document_id must be a UUID.")
    return parsed.hex


def _safe_html_snippet(raw: str, *, start_marker: str, end_marker: str) -> str:
    output: list[str] = []
    cursor = 0
    while True:
        start = raw.find(start_marker, cursor)
        if start < 0:
            output.append(html.escape(raw[cursor:]))
            break
        end = raw.find(end_marker, start + len(start_marker))
        if end < 0:
            output.append(html.escape(raw[cursor:]))
            break
        output.append(html.escape(raw[cursor:start]))
        output.extend(("<mark>", html.escape(raw[start + len(start_marker) : end]), "</mark>"))
        cursor = end + len(end_marker)
    return "".join(output)


def _as_utc_datetime(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
