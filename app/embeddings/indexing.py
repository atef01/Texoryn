"""Transactional page manifests, generation scheduling, and cleanup events."""

import hashlib
import json
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.storage.models import (
    DocumentPage,
    EmbeddingCleanupOutbox,
    EmbeddingGenerationRow,
    EmbeddingIndexJob,
    SemanticIndexState,
)


class EmbeddingIndexStateError(RuntimeError):
    """Semantic index control state is missing or inconsistent."""


def lock_semantic_index_state(session: Session) -> SemanticIndexState:
    """Acquire the common page-writer/activation lock in a portable write."""
    if session.get(SemanticIndexState, 1) is None:
        session.add(
            SemanticIndexState(
                id=1,
                page_epoch=0,
                lock_epoch=0,
                updated_at=datetime.now(UTC),
            )
        )
        session.flush()
    result = session.execute(
        update(SemanticIndexState)
        .where(SemanticIndexState.id == 1)
        .values(
            lock_epoch=SemanticIndexState.lock_epoch + 1,
            updated_at=datetime.now(UTC),
        )
    )
    if result.rowcount != 1:
        raise EmbeddingIndexStateError("semantic index control state is missing")
    state = session.get(SemanticIndexState, 1)
    if state is None:
        raise EmbeddingIndexStateError("semantic index control state is missing")
    return state


def page_content_fingerprint(text_norm: str, preprocessing_version: int) -> str:
    digest = hashlib.sha256()
    digest.update(str(preprocessing_version).encode("ascii"))
    digest.update(b"\0")
    digest.update(text_norm.encode("utf-8"))
    return digest.hexdigest()


def document_page_manifest(
    pages: tuple[DocumentPage, ...],
    preprocessing_version: int,
) -> tuple[str, tuple[tuple[str, str], ...]]:
    digest = hashlib.sha256()
    vectors: list[tuple[str, str]] = []
    for page in pages:
        fingerprint = page_content_fingerprint(page.text_norm, preprocessing_version)
        digest.update(page.id.encode("ascii"))
        digest.update(b"\0")
        digest.update(str(page.page_number).encode("ascii"))
        digest.update(b"\0")
        digest.update(fingerprint.encode("ascii"))
        digest.update(b"\n")
        if page.text_norm.strip() and "\x00" not in page.text_norm:
            vectors.append((page.id, fingerprint))
    return digest.hexdigest(), tuple(vectors)


def enqueue_document_indexing(
    session: Session,
    document_id: str,
    *,
    page_epoch: int,
) -> None:
    state = session.get(SemanticIndexState, 1)
    if state is None:
        raise EmbeddingIndexStateError("semantic index control state is missing")
    generation_ids = {
        generation_id
        for generation_id in (
            state.active_generation_id,
            state.staging_generation_id,
            state.rollback_generation_id,
        )
        if generation_id is not None
    }
    if not generation_ids:
        return
    pages = tuple(
        session.scalars(
            select(DocumentPage)
            .where(DocumentPage.document_id == document_id)
            .order_by(DocumentPage.page_number)
        )
    )
    now = datetime.now(UTC)
    generations = session.scalars(
        select(EmbeddingGenerationRow).where(
            EmbeddingGenerationRow.id.in_(generation_ids),
            EmbeddingGenerationRow.state.in_(("provisioning", "indexing", "active", "retained")),
        )
    )
    for generation in generations:
        document_fingerprint, _manifest = document_page_manifest(
            pages,
            generation.preprocessing_version,
        )
        job = session.scalar(
            select(EmbeddingIndexJob).where(
                EmbeddingIndexJob.generation_id == generation.id,
                EmbeddingIndexJob.document_id == document_id,
            )
        )
        if job is None:
            session.add(
                EmbeddingIndexJob(
                    id=uuid4().hex,
                    generation_id=generation.id,
                    document_id=document_id,
                    target_page_epoch=page_epoch,
                    target_fingerprint=document_fingerprint,
                    status="queued",
                    attempt_count=0,
                    indexed_page_count=0,
                    available_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
            continue
        job.target_page_epoch = page_epoch
        if job.target_fingerprint == document_fingerprint:
            job.updated_at = now
            continue
        job.target_fingerprint = document_fingerprint
        job.indexed_page_count = 0
        job.updated_at = now
        if job.status != "processing":
            job.status = "queued"
            job.attempt_count = 0
            job.indexed_page_count = 0
            job.completed_at = None
            job.error_code = None
            job.lease_expires_at = None
            job.worker_id = None
            job.claim_token = None
            job.available_at = now


def enqueue_page_cleanup(
    session: Session,
    document_id: str,
    page_ids: tuple[str, ...],
) -> None:
    if not page_ids:
        return
    now = datetime.now(UTC)
    generations = session.scalars(
        select(EmbeddingGenerationRow).where(
            EmbeddingGenerationRow.vector_store_provider == "qdrant",
            EmbeddingGenerationRow.state.not_in(("pruned", "deleting")),
        )
    )
    payload = json.dumps(sorted(set(page_ids)), separators=(",", ":"))
    for generation in generations:
        session.add(
            EmbeddingCleanupOutbox(
                id=uuid4().hex,
                generation_id=generation.id,
                document_id=document_id,
                operation="delete_pages",
                page_ids_json=payload,
                status="queued",
                attempt_count=0,
                created_at=now,
                updated_at=now,
            )
        )


def enqueue_document_cleanup(session: Session, document_id: str) -> None:
    now = datetime.now(UTC)
    generations = session.scalars(
        select(EmbeddingGenerationRow).where(
            EmbeddingGenerationRow.vector_store_provider == "qdrant",
            EmbeddingGenerationRow.state.not_in(("pruned", "deleting")),
        )
    )
    for generation in generations:
        session.add(
            EmbeddingCleanupOutbox(
                id=uuid4().hex,
                generation_id=generation.id,
                document_id=document_id,
                operation="delete_document",
                status="queued",
                attempt_count=0,
                created_at=now,
                updated_at=now,
            )
        )
