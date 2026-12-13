"""Typed data structures for grounded retrieval and citations."""

from dataclasses import dataclass

from app.search.contracts import RankingMetadata


@dataclass(frozen=True, slots=True)
class Question:
    text: str
    document_id: str | None = None


@dataclass(frozen=True, slots=True)
class RetrievedEvidence:
    source_id: str
    document_id: str
    original_filename: str
    page_number: int
    page_text: str
    relevance_score: float
    ranking: RankingMetadata | None = None


@dataclass(frozen=True, slots=True)
class ContextBundle:
    evidence: tuple[RetrievedEvidence, ...]
    serialized: str


@dataclass(frozen=True, slots=True)
class AnswerCitation:
    document_id: str
    original_filename: str
    page_number: int


@dataclass(frozen=True, slots=True)
class AnswerResult:
    answer: str
    citations: tuple[AnswerCitation, ...]
    evidence_count: int
    insufficient_evidence: bool
    provider: str | None
    model: str | None
