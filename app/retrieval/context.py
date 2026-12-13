"""Deterministic, bounded construction of page evidence context."""

import json
from collections.abc import Sequence

from app.retrieval.models import ContextBundle, RetrievedEvidence

_TRUNCATION_SUFFIX = " [truncated]"


class ContextBuilder:
    """Select top-ranked pages and cap both per-page and aggregate context size."""

    def __init__(
        self,
        *,
        max_pages: int,
        max_context_chars: int,
        max_page_chars: int,
    ) -> None:
        self._max_pages = max_pages
        self._max_context_chars = max_context_chars
        self._max_page_chars = max_page_chars

    def build(self, evidence: Sequence[RetrievedEvidence]) -> ContextBundle:
        selected: list[RetrievedEvidence] = []
        blocks: list[dict[str, object]] = []
        serialized = "[]"

        for item in evidence[: self._max_pages]:
            source_id = f"S{len(selected) + 1}"
            bounded_text = item.page_text[: self._max_page_chars]
            truncated = len(bounded_text) < len(item.page_text)
            candidate = _with_source(item, source_id, bounded_text, truncated)
            candidate_context = _serialize([*blocks, candidate])
            if len(candidate_context) > self._max_context_chars:
                available = self._largest_fitting_prefix(
                    item=item,
                    source_id=source_id,
                    prefix=bounded_text,
                    existing=blocks,
                )
                if available is None:
                    break
                candidate, candidate_context = available
                selected.append(_as_source(item, source_id))
                blocks.append(candidate)
                serialized = candidate_context
                break

            selected.append(_as_source(item, source_id))
            blocks.append(candidate)
            serialized = candidate_context

        return ContextBundle(tuple(selected), serialized)

    def _largest_fitting_prefix(
        self,
        *,
        item: RetrievedEvidence,
        source_id: str,
        prefix: str,
        existing: list[dict[str, object]],
    ) -> tuple[dict[str, object], str] | None:
        low = 0
        high = len(prefix)
        best: tuple[dict[str, object], str] | None = None
        while low <= high:
            middle = (low + high) // 2
            shortened = prefix[:middle]
            truncated = middle < len(item.page_text)
            block = _with_source(item, source_id, shortened, truncated)
            serialized = _serialize([*existing, block])
            if len(serialized) <= self._max_context_chars:
                best = (block, serialized)
                low = middle + 1
            else:
                high = middle - 1
        return best


def _as_source(item: RetrievedEvidence, source_id: str) -> RetrievedEvidence:
    return RetrievedEvidence(
        source_id=source_id,
        document_id=item.document_id,
        original_filename=item.original_filename,
        page_number=item.page_number,
        page_text=item.page_text,
        relevance_score=item.relevance_score,
        ranking=item.ranking,
    )


def _with_source(
    item: RetrievedEvidence,
    source_id: str,
    text: str,
    truncated: bool,
) -> dict[str, object]:
    return {
        "source_id": source_id,
        "document_id": item.document_id,
        "filename": item.original_filename,
        "page_number": item.page_number,
        "text": text + (_TRUNCATION_SUFFIX if truncated else ""),
    }


def _serialize(blocks: list[dict[str, object]]) -> str:
    return json.dumps(blocks, ensure_ascii=False, separators=(",", ":"))
