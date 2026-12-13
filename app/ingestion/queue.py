"""Durable, SQLite-backed processing job state transitions."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.parsers.models import ExtractedPage
from app.storage.documents import (
    DocumentNotFoundError,
    DocumentStatus,
    persist_extracted_pages,
    validate_extracted_pages,
)
from app.storage.models import Document, ProcessingJob

_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,99}$")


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


class ProcessingQueue:
    """Enqueue and claim one durable processing job per document."""

    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def enqueue(self, document_id: str, *, max_attempts: int) -> JobSnapshot:
        identifier = _validate_document_id(document_id)
        now = datetime.now(UTC)
        try:
            with self._sessions.begin() as session:
                document = session.get(Document, identifier)
                if document is None:
                    raise DocumentNotFoundError("document was not found")
                job = session.scalar(
                    select(ProcessingJob).where(ProcessingJob.document_id == identifier)
                )

                if document.status == DocumentStatus.COMPLETED:
                    raise ProcessingQueueError(
                        "document_already_completed",
                        "Document already completed; reprocessing is not automatic.",
                    )

                if document.status in {DocumentStatus.QUEUED, DocumentStatus.PROCESSING}:
                    if job is None or job.status != document.status:
                        raise ProcessingQueueError(
                            "processing_state_invalid",
                            "Document processing state is inconsistent.",
                        )
                    return _snapshot(job)

                if document.status == DocumentStatus.FAILED:
                    if job is None or job.status != "failed":
                        raise ProcessingQueueError(
                            "processing_state_invalid",
                            "Document processing state is inconsistent.",
                        )
                    if job.attempt_count >= max_attempts:
                        raise ProcessingQueueError(
                            "retry_exhausted",
                            "The maximum processing attempts have been reached.",
                        )
                    job.status = "queued"
                    job.error_code = None
                    job.completed_at = None
                    job.lease_expires_at = None
                    job.worker_id = None
                    job.updated_at = now
                elif document.status == DocumentStatus.UPLOADED:
                    if job is not None:
                        raise ProcessingQueueError(
                            "processing_state_invalid",
                            "Document processing state is inconsistent.",
                        )
                    job = ProcessingJob(
                        document_id=identifier,
                        status="queued",
                        attempt_count=0,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(job)
                else:
                    raise ProcessingQueueError(
                        "processing_state_invalid",
                        "Document processing state is inconsistent.",
                    )

                document.status = DocumentStatus.QUEUED
                document.error_code = None
                document.updated_at = now
                session.flush()
                return _snapshot(job)
        except IntegrityError:
            current = self.get_for_document(identifier)
            if current is not None and current.status in {"queued", "processing"}:
                return current
            raise ProcessingQueueError(
                "processing_enqueue_failed",
                "Processing could not be queued.",
            ) from None

    def get_for_document(self, document_id: str) -> JobSnapshot | None:
        identifier = _validate_document_id(document_id)
        with self._sessions() as session:
            job = session.scalar(
                select(ProcessingJob).where(ProcessingJob.document_id == identifier)
            )
            return _snapshot(job) if job is not None else None

    def claim_next(
        self,
        *,
        worker_id: str,
        max_attempts: int,
        lease_seconds: int,
    ) -> ClaimedJob | None:
        if type(max_attempts) is not int or max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer")
        if type(lease_seconds) is not int or lease_seconds < 1:
            raise ValueError("lease_seconds must be a positive integer")
        now = datetime.now(UTC)
        lease_expires = now + timedelta(seconds=lease_seconds)
        with self._sessions.begin() as session:
            self._recover_stale(session, now, max_attempts)
            session.flush()
            while True:
                candidate = session.scalar(
                    select(ProcessingJob)
                    .where(
                        ProcessingJob.status == "queued",
                        ProcessingJob.attempt_count < max_attempts,
                    )
                    .order_by(ProcessingJob.created_at, ProcessingJob.id)
                    .limit(1)
                )
                if candidate is None:
                    return None

                result = session.execute(
                    update(ProcessingJob)
                    .where(
                        ProcessingJob.id == candidate.id,
                        ProcessingJob.status == "queued",
                        ProcessingJob.attempt_count < max_attempts,
                    )
                    .values(
                        status="processing",
                        attempt_count=ProcessingJob.attempt_count + 1,
                        started_at=now,
                        updated_at=now,
                        lease_expires_at=lease_expires,
                        worker_id=worker_id,
                    )
                )
                if result.rowcount != 1:
                    continue

                document = session.get(Document, candidate.document_id)
                if document is None:
                    session.delete(candidate)
                    continue
                if document.status != DocumentStatus.QUEUED:
                    candidate.status = "failed"
                    candidate.error_code = "processing_state_invalid"
                    candidate.completed_at = now
                    candidate.lease_expires_at = None
                    candidate.worker_id = None
                    if document.status not in {
                        DocumentStatus.COMPLETED,
                        DocumentStatus.FAILED,
                    }:
                        document.status = DocumentStatus.FAILED
                        document.error_code = "processing_state_invalid"
                        document.updated_at = now
                    session.flush()
                    continue

                document.status = DocumentStatus.PROCESSING
                document.updated_at = now
                session.flush()
                claimed = session.get(ProcessingJob, candidate.id)
                return ClaimedJob(
                    id=claimed.id,
                    document_id=document.id,
                    storage_key=document.storage_key,
                    attempt_count=claimed.attempt_count,
                    worker_id=worker_id,
                )

    def complete(
        self,
        job_id: str,
        *,
        worker_id: str,
        pages: tuple[ExtractedPage, ...],
    ) -> None:
        pages = validate_extracted_pages(pages)
        now = datetime.now(UTC)
        with self._sessions.begin() as session:
            job = self._owned_job(session, job_id, worker_id)
            persist_extracted_pages(session, job.document_id, pages)
            job.status = "completed"
            job.completed_at = now
            job.updated_at = now
            job.error_code = None
            job.lease_expires_at = None
            job.worker_id = None
            session.flush()

    def fail(self, job_id: str, *, worker_id: str, error_code: str) -> None:
        if not isinstance(error_code, str) or not _ERROR_CODE_RE.fullmatch(error_code):
            error_code = "processing_failed"
        now = datetime.now(UTC)
        with self._sessions.begin() as session:
            job = self._owned_job(session, job_id, worker_id)
            document = session.get(Document, job.document_id)
            if document is None:
                raise ProcessingQueueError("document_not_found", "Processing document is missing.")
            if document.status != DocumentStatus.PROCESSING:
                raise ProcessingQueueError(
                    "processing_state_invalid",
                    "Document processing state is inconsistent.",
                )
            job.status = "failed"
            job.completed_at = now
            job.updated_at = now
            job.error_code = error_code
            job.lease_expires_at = None
            job.worker_id = None
            document.status = DocumentStatus.FAILED
            document.error_code = error_code
            document.updated_at = now
            session.flush()

    def interrupt(self, job_id: str, *, worker_id: str, max_attempts: int) -> None:
        now = datetime.now(UTC)
        with self._sessions.begin() as session:
            job = self._owned_job(session, job_id, worker_id)
            document = session.get(Document, job.document_id)
            if document is None:
                raise ProcessingQueueError("document_not_found", "Processing document is missing.")
            if document.status != DocumentStatus.PROCESSING:
                raise ProcessingQueueError(
                    "processing_state_invalid",
                    "Document processing state is inconsistent.",
                )
            job.updated_at = now
            job.lease_expires_at = None
            job.worker_id = None
            if job.attempt_count < max_attempts:
                job.status = "queued"
                job.error_code = None
                document.status = DocumentStatus.QUEUED
                document.error_code = None
            else:
                job.status = "failed"
                job.completed_at = now
                job.error_code = "worker_interrupted"
                document.status = DocumentStatus.FAILED
                document.error_code = "worker_interrupted"
            document.updated_at = now
            session.flush()

    def _recover_stale(
        self,
        session: Session,
        now: datetime,
        max_attempts: int,
    ) -> None:
        stale_jobs = session.scalars(
            select(ProcessingJob).where(
                ProcessingJob.status == "processing",
                ProcessingJob.lease_expires_at <= now,
            )
        )
        for job in stale_jobs:
            document = session.get(Document, job.document_id)
            job.lease_expires_at = None
            job.worker_id = None
            job.updated_at = now
            if document is None:
                job.status = "failed"
                job.completed_at = now
                job.error_code = "document_not_found"
                continue
            if document.status != DocumentStatus.PROCESSING:
                job.status = "failed"
                job.completed_at = now
                job.error_code = "processing_state_invalid"
                if document.status not in {
                    DocumentStatus.COMPLETED,
                    DocumentStatus.FAILED,
                }:
                    document.status = DocumentStatus.FAILED
                    document.error_code = "processing_state_invalid"
                    document.updated_at = now
                continue
            if job.attempt_count < max_attempts:
                job.status = "queued"
                job.error_code = None
                document.status = DocumentStatus.QUEUED
                document.error_code = None
            else:
                job.status = "failed"
                job.completed_at = now
                job.error_code = "worker_interrupted"
                document.status = DocumentStatus.FAILED
                document.error_code = "worker_interrupted"
            document.updated_at = now

    @staticmethod
    def _owned_job(session: Session, job_id: str, worker_id: str) -> ProcessingJob:
        job = session.get(ProcessingJob, job_id)
        if job is None or job.status != "processing" or job.worker_id != worker_id:
            raise ProcessingQueueError(
                "processing_claim_lost",
                "The worker no longer owns this processing job.",
            )
        return job


def _validate_document_id(document_id: str) -> str:
    try:
        parsed = UUID(document_id)
    except (TypeError, ValueError, AttributeError):
        raise ProcessingQueueError(
            "invalid_document_id",
            "Document identifier is invalid.",
        ) from None
    if document_id.lower() not in {parsed.hex, str(parsed)}:
        raise ProcessingQueueError("invalid_document_id", "Document identifier is invalid.")
    return parsed.hex


def _snapshot(job: ProcessingJob) -> JobSnapshot:
    return JobSnapshot(
        id=job.id,
        document_id=job.document_id,
        status=job.status,
        attempt_count=job.attempt_count,
        created_at=job.created_at,
        updated_at=job.updated_at,
        completed_at=job.completed_at,
        error_code=job.error_code,
    )
