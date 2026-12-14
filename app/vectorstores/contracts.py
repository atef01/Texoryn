"""Provider-independent vector generation and storage contracts."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from app.embeddings.contracts import EmbeddingIdentity

VectorStoreName = Literal["pgvector", "qdrant"]
GenerationState = Literal[
    "provisioning",
    "indexing",
    "verifying",
    "active",
    "retained",
    "failed",
    "deleting",
    "pruned",
]


class VectorStoreError(RuntimeError):
    """A safe vector-store failure with a stable code and retry classification."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class EmbeddingGeneration:
    id: str
    identity: EmbeddingIdentity
    vector_store: VectorStoreName
    state: GenerationState
    index_strategy: str
    created_at: str
    vector_store_endpoint: str | None = None


@dataclass(frozen=True, slots=True)
class PageVector:
    document_id: str
    page_id: str
    page_number: int
    content_fingerprint: str
    vector: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class VectorMatch:
    document_id: str
    page_id: str
    page_number: int
    content_fingerprint: str
    similarity: float


@dataclass(frozen=True, slots=True)
class VectorStoreCapabilities:
    provider: VectorStoreName
    index_strategy: str
    minimum_dimension: int
    maximum_dimension: int | None
    supports_document_filter: bool


@dataclass(frozen=True, slots=True)
class GenerationVerification:
    expected_page_count: int
    verified_page_count: int
    missing_page_ids: tuple[str, ...] = ()
    stale_page_ids: tuple[str, ...] = ()
    blocked_reason: str | None = None

    @property
    def complete(self) -> bool:
        return (
            self.expected_page_count == self.verified_page_count
            and not self.missing_page_ids
            and not self.stale_page_ids
            and self.blocked_reason is None
        )


@runtime_checkable
class VectorStore(Protocol):
    """Provision and query isolated embedding generations."""

    @property
    def capabilities(self) -> VectorStoreCapabilities: ...

    def check_available(self) -> bool: ...

    def ensure_generation(self, generation: EmbeddingGeneration) -> None: ...

    def upsert(
        self,
        generation: EmbeddingGeneration,
        vectors: Sequence[PageVector],
    ) -> None: ...

    def search(
        self,
        generation: EmbeddingGeneration,
        vector: Sequence[float],
        *,
        limit: int,
        document_id: str | None = None,
    ) -> tuple[VectorMatch, ...]: ...

    def verify_generation(
        self,
        generation: EmbeddingGeneration,
        expected: Iterable[tuple[str, str]],
    ) -> GenerationVerification: ...

    def verify_pages(
        self,
        generation: EmbeddingGeneration,
        expected: Iterable[tuple[str, str]],
    ) -> GenerationVerification: ...

    def delete_pages(self, generation: EmbeddingGeneration, page_ids: Sequence[str]) -> None: ...

    def delete_document(self, generation: EmbeddingGeneration, document_id: str) -> None: ...

    def delete_generation(self, generation: EmbeddingGeneration) -> None: ...
