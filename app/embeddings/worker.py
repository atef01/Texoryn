"""Leased semantic indexing and vector cleanup workers."""

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.embeddings.contracts import EmbeddingProviderError
from app.embeddings.generations import _to_generation
from app.embeddings.indexing import document_page_manifest
from app.embeddings.providers import SemanticProviders
from app.storage.models import (
    Document,
    DocumentPage,
    EmbeddingCleanupOutbox,
    EmbeddingGenerationRow,
    EmbeddingIndexJob,
    SemanticIndexState,
)
from app.vectorstores.contracts import PageVector, VectorStoreError

logger = logging.getLogger("texoryn.embedding_worker")


@dataclass(frozen=True, slots=True)
class ClaimedIndexJob:
    id: str
    generation_id: str
    document_id: str
    worker_id: str
    claim_token: str
    target_fingerprint: str
    attempt_count: int


@dataclass(frozen=True, slots=True)
class ClaimedCleanup:
    id: str
    generation_id: str
    document_id: str
    operation: str
    page_ids_json: str | None
    worker_id: str
    claim_token: str
    attempt_count: int


class EmbeddingIndexWorker:
    """Processes durable semantic jobs separately from document parsing jobs."""

    def __init__(
        self,
        settings: Settings,
        sessions: sessionmaker[Session],
        providers: SemanticProviders,
    ) -> None:
        self._settings = settings
        self._sessions = sessions
        self._providers = providers
        self._worker_id = uuid4().hex

    async def run_once(self) -> bool:
        lease_seconds = max(60, int(self._settings.embedding_timeout_seconds * 4))
        job = self._claim_index_job(lease_seconds)
        if job is not None:
            await self._process_index_job(job, lease_seconds)
            return True
        cleanup = self._claim_cleanup(lease_seconds)
        if cleanup is not None:
            self._process_cleanup(cleanup)
            return True
        return False

    def _claim_index_job(self, lease_seconds: int) -> ClaimedIndexJob | None:
        now = datetime.now(UTC)
        expires = now + timedelta(seconds=lease_seconds)
        with self._sessions.begin() as session:
            session.execute(
                update(EmbeddingIndexJob)
                .where(
                    EmbeddingIndexJob.status == "processing",
                    EmbeddingIndexJob.lease_expires_at <= now,
                    EmbeddingIndexJob.attempt_count >= self._settings.embedding_max_retries,
                )
                .values(
                    status="failed",
                    error_code="index_lease_expired",
                    lease_expires_at=None,
                    worker_id=None,
                    claim_token=None,
                    updated_at=now,
                )
            )
            eligible = or_(
                EmbeddingIndexJob.status == "queued",
                and_(
                    EmbeddingIndexJob.status == "processing",
                    EmbeddingIndexJob.lease_expires_at <= now,
                ),
            )
            candidate = session.execute(
                select(EmbeddingIndexJob, EmbeddingGenerationRow)
                .join(
                    EmbeddingGenerationRow,
                    EmbeddingGenerationRow.id == EmbeddingIndexJob.generation_id,
                )
                .join(SemanticIndexState, SemanticIndexState.id == 1)
                .where(
                    eligible,
                    EmbeddingIndexJob.available_at <= now,
                    EmbeddingIndexJob.attempt_count < self._settings.embedding_max_retries,
                    EmbeddingGenerationRow.state.in_(("indexing", "active", "retained")),
                    or_(
                        EmbeddingGenerationRow.id == SemanticIndexState.active_generation_id,
                        EmbeddingGenerationRow.id == SemanticIndexState.staging_generation_id,
                        EmbeddingGenerationRow.id == SemanticIndexState.rollback_generation_id,
                    ),
                )
                .order_by(EmbeddingIndexJob.available_at, EmbeddingIndexJob.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            ).first()
            if candidate is None:
                return None
            row, _generation = candidate
            claim_token = uuid4().hex
            result = session.execute(
                update(EmbeddingIndexJob)
                .where(
                    EmbeddingIndexJob.id == row.id,
                    eligible,
                    EmbeddingIndexJob.attempt_count < self._settings.embedding_max_retries,
                )
                .values(
                    status="processing",
                    attempt_count=EmbeddingIndexJob.attempt_count + 1,
                    started_at=now,
                    completed_at=None,
                    error_code=None,
                    indexed_page_count=0,
                    lease_expires_at=expires,
                    worker_id=self._worker_id,
                    claim_token=claim_token,
                    updated_at=now,
                )
            )
            if result.rowcount != 1:
                return None
            return ClaimedIndexJob(
                id=row.id,
                generation_id=row.generation_id,
                document_id=row.document_id,
                worker_id=self._worker_id,
                claim_token=claim_token,
                target_fingerprint=row.target_fingerprint,
                attempt_count=row.attempt_count + 1,
            )

    async def _process_index_job(self, job: ClaimedIndexJob, lease_seconds: int) -> None:
        try:
            with self._sessions() as session:
                generation_row = session.get(EmbeddingGenerationRow, job.generation_id)
                document = session.get(Document, job.document_id)
                if generation_row is None or document is None or document.status != "completed":
                    self._complete_index_job(job, indexed_page_count=0)
                    return
                generation = _to_generation(generation_row)
                pages = tuple(
                    session.scalars(
                        select(DocumentPage)
                        .where(DocumentPage.document_id == job.document_id)
                        .order_by(DocumentPage.page_number)
                    )
                )
                current_fingerprint, expected = document_page_manifest(
                    pages,
                    generation.identity.preprocessing_version,
                )
            if current_fingerprint != job.target_fingerprint:
                self._reschedule_index_job(job)
                return

            store = self._providers.vector_store(generation)
            store.ensure_generation(generation)
            expected_ids = {page_id for page_id, _ in expected}
            page_map = {page.id: page for page in pages}
            stale_ids = tuple(page.id for page in pages if page.id not in expected_ids)
            if stale_ids:
                store.delete_pages(generation, stale_ids)

            provider = self._providers.embedding(generation.identity)
            batch_size = min(self._settings.embedding_batch_size, provider.max_batch_size)
            by_id = dict(expected)
            indexable_pages = [page_map[page_id] for page_id in by_id]
            for offset in range(0, len(indexable_pages), batch_size):
                if not self._renew_index_job(job, lease_seconds):
                    return
                batch = indexable_pages[offset : offset + batch_size]
                embeddings = await provider.embed_documents([page.text_norm for page in batch])
                if len(embeddings) != len(batch):
                    raise EmbeddingProviderError(
                        "invalid_embedding_response",
                        "Embedding provider returned an incomplete batch.",
                        retryable=True,
                    )
                vectors = tuple(
                    PageVector(
                        document_id=job.document_id,
                        page_id=page.id,
                        page_number=page.page_number,
                        content_fingerprint=by_id[page.id],
                        vector=embedding,
                    )
                    for page, embedding in zip(batch, embeddings, strict=True)
                )
                if not self._renew_index_job(job, lease_seconds):
                    return
                store.upsert(generation, vectors)

            verification = store.verify_pages(generation, expected)
            if not verification.complete:
                raise VectorStoreError(
                    "indexed_pages_unverified",
                    "The stored page vectors did not pass generation verification.",
                    retryable=True,
                )
            self._complete_index_job(job, indexed_page_count=len(expected))
        except asyncio.CancelledError:
            raise
        except (EmbeddingProviderError, VectorStoreError) as exc:
            self._retry_index_job(job, exc.code, exc.retryable)
        except Exception:
            self._retry_index_job(job, "embedding_index_failed", True)

    def _renew_index_job(self, job: ClaimedIndexJob, lease_seconds: int) -> bool:
        now = datetime.now(UTC)
        with self._sessions.begin() as session:
            result = session.execute(
                update(EmbeddingIndexJob)
                .where(
                    EmbeddingIndexJob.id == job.id,
                    EmbeddingIndexJob.status == "processing",
                    EmbeddingIndexJob.worker_id == job.worker_id,
                    EmbeddingIndexJob.claim_token == job.claim_token,
                )
                .values(
                    lease_expires_at=now + timedelta(seconds=lease_seconds),
                    updated_at=now,
                )
            )
            return result.rowcount == 1

    def _complete_index_job(self, job: ClaimedIndexJob, *, indexed_page_count: int) -> None:
        now = datetime.now(UTC)
        with self._sessions.begin() as session:
            row = session.get(EmbeddingIndexJob, job.id)
            if (
                row is None
                or row.status != "processing"
                or row.worker_id != job.worker_id
                or row.claim_token != job.claim_token
            ):
                return
            if row.target_fingerprint != job.target_fingerprint:
                row.status = "queued"
                row.attempt_count = 0
                row.error_code = None
                row.available_at = now
                row.lease_expires_at = None
                row.worker_id = None
                row.claim_token = None
                row.updated_at = now
                return
            row.status = "completed"
            row.indexed_page_count = indexed_page_count
            row.completed_at = now
            row.error_code = None
            row.lease_expires_at = None
            row.worker_id = None
            row.claim_token = None
            row.updated_at = now
            generation = session.get(EmbeddingGenerationRow, row.generation_id)
            if generation is not None:
                session.flush()
                generation.indexed_page_count = self._count_indexed_pages(session, generation.id)
                generation.updated_at = now

    @staticmethod
    def _count_indexed_pages(session: Session, generation_id: str) -> int:
        return int(
            session.scalar(
                select(func.coalesce(func.sum(EmbeddingIndexJob.indexed_page_count), 0)).where(
                    EmbeddingIndexJob.generation_id == generation_id,
                    EmbeddingIndexJob.status == "completed",
                )
            )
            or 0
        )

    def _reschedule_index_job(self, job: ClaimedIndexJob) -> None:
        now = datetime.now(UTC)
        with self._sessions.begin() as session:
            row = self._owned_index_job(session, job)
            if row is None:
                return
            generation = session.get(EmbeddingGenerationRow, row.generation_id)
            pages = tuple(
                session.scalars(
                    select(DocumentPage)
                    .where(DocumentPage.document_id == row.document_id)
                    .order_by(DocumentPage.page_number)
                )
            )
            state = session.get(SemanticIndexState, 1)
            if generation is None or state is None:
                row.status = "failed"
                row.error_code = "index_state_missing"
                row.lease_expires_at = None
                row.worker_id = None
                row.claim_token = None
                row.updated_at = now
                return
            current_fingerprint, _manifest = document_page_manifest(
                pages,
                generation.preprocessing_version,
            )
            row.target_fingerprint = current_fingerprint
            row.target_page_epoch = state.page_epoch
            row.status = "queued"
            row.attempt_count = 0
            row.error_code = None
            row.available_at = now
            row.lease_expires_at = None
            row.worker_id = None
            row.claim_token = None
            row.updated_at = now

    def _retry_index_job(self, job: ClaimedIndexJob, code: str, retryable: bool) -> None:
        now = datetime.now(UTC)
        with self._sessions.begin() as session:
            row = self._owned_index_job(session, job)
            if row is None:
                return
            if row.target_fingerprint != job.target_fingerprint:
                pages = tuple(
                    session.scalars(
                        select(DocumentPage)
                        .where(DocumentPage.document_id == row.document_id)
                        .order_by(DocumentPage.page_number)
                    )
                )
                generation = session.get(EmbeddingGenerationRow, row.generation_id)
                state = session.get(SemanticIndexState, 1)
                if generation is not None and state is not None:
                    fingerprint, _manifest = document_page_manifest(
                        pages,
                        generation.preprocessing_version,
                    )
                    row.target_fingerprint = fingerprint
                    row.target_page_epoch = state.page_epoch
                row.status = "queued"
                row.attempt_count = 0
                row.error_code = None
                row.available_at = now
            elif retryable and row.attempt_count < self._settings.embedding_max_retries:
                row.status = "queued"
                row.error_code = None
                row.available_at = now + timedelta(seconds=min(300, 2 ** min(row.attempt_count, 8)))
            else:
                row.status = "failed"
                row.error_code = _safe_code(code)
            row.lease_expires_at = None
            row.worker_id = None
            row.claim_token = None
            row.updated_at = now
        logger.warning(
            "Semantic indexing attempt failed",
            extra={"job_id": job.id, "error_code": _safe_code(code)},
        )

    @staticmethod
    def _owned_index_job(session: Session, job: ClaimedIndexJob) -> EmbeddingIndexJob | None:
        row = session.get(EmbeddingIndexJob, job.id)
        if (
            row is None
            or row.status != "processing"
            or row.worker_id != job.worker_id
            or row.claim_token != job.claim_token
        ):
            return None
        return row

    def _claim_cleanup(self, lease_seconds: int) -> ClaimedCleanup | None:
        now = datetime.now(UTC)
        with self._sessions.begin() as session:
            session.execute(
                update(EmbeddingCleanupOutbox)
                .where(
                    EmbeddingCleanupOutbox.status == "processing",
                    EmbeddingCleanupOutbox.lease_expires_at <= now,
                    EmbeddingCleanupOutbox.attempt_count >= self._settings.embedding_max_retries,
                )
                .values(
                    status="failed",
                    error_code="cleanup_lease_expired",
                    lease_expires_at=None,
                    worker_id=None,
                    claim_token=None,
                    updated_at=now,
                )
            )
            eligible = or_(
                EmbeddingCleanupOutbox.status == "queued",
                and_(
                    EmbeddingCleanupOutbox.status == "processing",
                    EmbeddingCleanupOutbox.lease_expires_at <= now,
                ),
            )
            candidate = session.execute(
                select(EmbeddingCleanupOutbox)
                .join(
                    EmbeddingGenerationRow,
                    EmbeddingGenerationRow.id == EmbeddingCleanupOutbox.generation_id,
                )
                .where(
                    eligible,
                    EmbeddingCleanupOutbox.available_at <= now,
                    EmbeddingCleanupOutbox.attempt_count < self._settings.embedding_max_retries,
                    EmbeddingGenerationRow.state.not_in(("pruned",)),
                    EmbeddingGenerationRow.vector_store_provider == "qdrant",
                )
                .order_by(EmbeddingCleanupOutbox.available_at, EmbeddingCleanupOutbox.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            ).scalar_one_or_none()
            if candidate is None:
                return None
            token = uuid4().hex
            result = session.execute(
                update(EmbeddingCleanupOutbox)
                .where(EmbeddingCleanupOutbox.id == candidate.id, eligible)
                .values(
                    status="processing",
                    attempt_count=EmbeddingCleanupOutbox.attempt_count + 1,
                    lease_expires_at=now + timedelta(seconds=lease_seconds),
                    worker_id=self._worker_id,
                    claim_token=token,
                    error_code=None,
                    updated_at=now,
                )
            )
            if result.rowcount != 1:
                return None
            return ClaimedCleanup(
                id=candidate.id,
                generation_id=candidate.generation_id,
                document_id=candidate.document_id,
                operation=candidate.operation,
                page_ids_json=candidate.page_ids_json,
                worker_id=self._worker_id,
                claim_token=token,
                attempt_count=candidate.attempt_count + 1,
            )

    def _process_cleanup(self, cleanup: ClaimedCleanup) -> None:
        try:
            with self._sessions() as session:
                row = session.get(EmbeddingGenerationRow, cleanup.generation_id)
                if row is None:
                    self._complete_cleanup(cleanup)
                    return
                generation = _to_generation(row)
            store = self._providers.vector_store(generation)
            if cleanup.operation == "delete_document":
                store.delete_document(generation, cleanup.document_id)
            elif cleanup.operation == "delete_pages":
                raw_ids = json.loads(cleanup.page_ids_json or "[]")
                if not isinstance(raw_ids, list) or any(
                    not isinstance(item, str) for item in raw_ids
                ):
                    raise ValueError("invalid cleanup page identifiers")
                store.delete_pages(generation, raw_ids)
            self._complete_cleanup(cleanup)
        except Exception as exc:
            code = getattr(exc, "code", "vector_cleanup_failed")
            self._retry_cleanup(cleanup, _safe_code(code), bool(getattr(exc, "retryable", True)))

    def _complete_cleanup(self, cleanup: ClaimedCleanup) -> None:
        with self._sessions.begin() as session:
            row = session.get(EmbeddingCleanupOutbox, cleanup.id)
            if not self._owns_cleanup(row, cleanup):
                return
            row.status = "completed"
            row.error_code = None
            row.lease_expires_at = None
            row.worker_id = None
            row.claim_token = None
            row.updated_at = datetime.now(UTC)

    def _retry_cleanup(self, cleanup: ClaimedCleanup, code: str, retryable: bool) -> None:
        now = datetime.now(UTC)
        with self._sessions.begin() as session:
            row = session.get(EmbeddingCleanupOutbox, cleanup.id)
            if not self._owns_cleanup(row, cleanup):
                return
            if retryable and row.attempt_count < self._settings.embedding_max_retries:
                row.status = "queued"
                row.available_at = now + timedelta(seconds=min(300, 2 ** min(row.attempt_count, 8)))
                row.error_code = None
            else:
                row.status = "failed"
                row.error_code = _safe_code(code)
            row.lease_expires_at = None
            row.worker_id = None
            row.claim_token = None
            row.updated_at = now
        logger.warning(
            "Vector cleanup attempt failed",
            extra={"outbox_id": cleanup.id, "error_code": _safe_code(code)},
        )

    @staticmethod
    def _owns_cleanup(row: EmbeddingCleanupOutbox | None, claim: ClaimedCleanup) -> bool:
        return (
            row is not None
            and row.status == "processing"
            and row.worker_id == claim.worker_id
            and row.claim_token == claim.claim_token
        )


def _safe_code(code: object) -> str:
    if not isinstance(code, str) or not code.replace("_", "").isalnum():
        return "embedding_index_failed"
    return code[:100]
