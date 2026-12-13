"""Provider-independent query validation for PostgreSQL search syntax."""

import pytest

from app.search.contracts import SearchQueryError
from app.search.postgresql import _validate_options


def test_postgresql_compiler_preserves_terms_phrases_and_boolean_queries() -> None:
    assert (
        _validate_options(
            "quick AND fox",
            page=1,
            page_size=20,
            document_id=None,
            page_text_max_chars=0,
        ).query
        == '"quick" "fox"'
    )
    assert (
        _validate_options(
            '"quick brown" OR rabbit',
            page=1,
            page_size=20,
            document_id=None,
            page_text_max_chars=0,
        ).query
        == '"quick brown" OR "rabbit"'
    )


def test_postgresql_compiler_rejects_prefix_and_malformed_queries() -> None:
    with pytest.raises(SearchQueryError, match="prefix"):
        _validate_options(
            "qui*",
            page=1,
            page_size=20,
            document_id=None,
            page_text_max_chars=0,
        )
    with pytest.raises(SearchQueryError):
        _validate_options(
            "term OR",
            page=1,
            page_size=20,
            document_id=None,
            page_text_max_chars=0,
        )
