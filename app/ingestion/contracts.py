"""Application-facing durable processing queue contract and values."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from app.parsers.models import ExtractedPage


class ProcessingQueueError(RuntimeError):
    """Safe queue failure with a stable application code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class JobSnapshot:
    id: str
    document_id: str
    status: str
    attempt_count: int
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None
    error_code: str | None


@dataclass(frozen=True, slots=True)
class ClaimedJob:
    id: str
    document_id: str
    storage_key: str
    attempt_count: int
    worker_id: str


@runtime_checkable
class ProcessingJobProvider(Protocol):
    """Durable job state, claims, retries, leases, and recovery operations."""

    def check_available(self) -> bool: ...

    def enqueue(self, document_id: str, *, max_attempts: int) -> JobSnapshot: ...

    def get_for_document(self, document_id: str) -> JobSnapshot | None: ...

    def claim_next(
        self,
        *,
        worker_id: str,
        max_attempts: int,
        lease_seconds: int,
    ) -> ClaimedJob | None:
        """Recover expired claims and atomically claim one eligible queued job."""
        ...

    def complete(
        self,
        job_id: str,
        *,
        worker_id: str,
        pages: tuple[ExtractedPage, ...],
    ) -> None: ...

    def fail(self, job_id: str, *, worker_id: str, error_code: str) -> None: ...

    def interrupt(self, job_id: str, *, worker_id: str, max_attempts: int) -> None: ...
