"""Staged, verified, and recoverable semantic-index generation management."""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.embeddings.indexing import (
    document_page_manifest,
    enqueue_document_indexing,
    lock_semantic_index_state,
)
from app.embeddings.providers import SemanticProviders
from app.storage.models import (
    Document,
    DocumentPage,
    EmbeddingCleanupOutbox,
    EmbeddingGenerationRow,
    EmbeddingIndexJob,
    SemanticIndexState,
)
from app.vectorstores.common import pgvector_index_strategy
from app.vectorstores.contracts import EmbeddingGeneration, GenerationVerification


class GenerationOperationError(RuntimeError):
    """A safe, actionable generation lifecycle failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class GenerationSummary:
    id: str
    embedding_provider: str
    embedding_model: str
    embedding_dimension: int
    vector_store_provider: str
    state: str
    expected_page_count: int
    indexed_page_count: int
    active: bool
    staging: bool
    rollback: bool


class GenerationManager:
    """Coordinates durable generation metadata and external vector-store operations."""

    def __init__(
        self,
        settings: Settings,
        sessions: sessionmaker[Session],
        providers: SemanticProviders,
    ) -> None:
        self._settings = settings
        self._sessions = sessions
        self._providers = providers

    def stage(self) -> str:
        if not self._settings.semantic_enabled:
            raise GenerationOperationError(
                "semantic_search_disabled",
                "Enable semantic search before creating an embedding generation.",
            )
        identity = self._configured_identity()
        vector_store = self._settings.vector_store_provider
        if vector_store is None:
            raise GenerationOperationError(
                "vector_store_unconfigured",
                "No vector-store provider is configured.",
            )
        vector_endpoint = self._settings.qdrant_url if vector_store == "qdrant" else None
        profile = _profile_fingerprint(identity, vector_store, vector_endpoint)
        now = datetime.now(UTC)

        with self._sessions.begin() as session:
            state = lock_semantic_index_state(session)
            if state.active_generation_id is not None:
                active = session.get(EmbeddingGenerationRow, state.active_generation_id)
                if active is not None and active.profile_fingerprint == profile:
                    return active.id
            if state.staging_generation_id is not None:
                staging = session.get(EmbeddingGenerationRow, state.staging_generation_id)
                if staging is None:
                    raise GenerationOperationError(
                        "staging_generation_missing",
                        "The staging generation pointer is inconsistent; inspect semantic state.",
                    )
                if staging.profile_fingerprint != profile:
                    raise GenerationOperationError(
                        "staging_generation_busy",
                        "A different generation is already staged; activate or discard it first.",
                    )
                generation_id = staging.id
                if staging.state == "failed":
                    staging.state = "provisioning"
                    staging.failure_code = None
                    staging.updated_at = now
            else:
                generation_id = uuid4().hex
                index_strategy = (
                    pgvector_index_strategy(identity.dimension)
                    if vector_store == "pgvector"
                    else "qdrant_hnsw"
                )
                staging = EmbeddingGenerationRow(
                    id=generation_id,
                    profile_fingerprint=profile,
                    embedding_provider=identity.provider,
                    embedding_model=identity.model,
                    embedding_dimension=identity.dimension,
                    embedding_endpoint=identity.endpoint,
                    embedding_device=identity.device,
                    normalization=identity.normalization,
                    preprocessing_version=identity.preprocessing_version,
                    vector_store_provider=vector_store,
                    vector_store_endpoint=vector_endpoint,
                    index_strategy=index_strategy,
                    state="provisioning",
                    expected_page_count=0,
                    indexed_page_count=0,
                    created_at=now,
                    updated_at=now,
                )
                session.add(staging)
                state.staging_generation_id = generation_id
                session.flush()

            generation = _to_generation(staging)
            documents = session.scalars(select(Document.id).where(Document.status == "completed"))
            for document_id in documents:
                enqueue_document_indexing(
                    session,
                    document_id,
                    page_epoch=state.page_epoch,
                )
            expected_count = self._expected_count(session, staging)
            staging.expected_page_count = expected_count
            staging.updated_at = now
            session.flush()

        try:
            self._providers.vector_store(generation).ensure_generation(generation)
        except Exception as exc:
            self._mark_generation_failure(generation_id, _safe_error_code(exc))
            raise GenerationOperationError(
                _safe_error_code(exc),
                "The vector generation could not be provisioned; resolve the provider issue "
                "and retry staging.",
            ) from None
        with self._sessions.begin() as session:
            row = session.get(EmbeddingGenerationRow, generation_id)
            if row is None:
                raise GenerationOperationError(
                    "generation_missing",
                    "The provisioned generation metadata no longer exists.",
                )
            if row.state == "provisioning":
                row.state = "indexing"
            row.failure_code = None
            row.updated_at = datetime.now(UTC)
        self.activate_if_ready(generation_id)
        return generation_id

    def activate_if_ready(self, generation_id: str) -> GenerationVerification:
        with self._sessions() as session:
            row = session.get(EmbeddingGenerationRow, generation_id)
            state = session.get(SemanticIndexState, 1)
            if row is None or state is None:
                raise GenerationOperationError(
                    "generation_missing",
                    "The requested generation or semantic state does not exist.",
                )
            generation = _to_generation(row)
            page_epoch = state.page_epoch
            page_digest, expected = self._snapshot(session, row)
            expected_count = len(expected)
        try:
            verification = self._providers.vector_store(generation).verify_generation(
                generation,
                expected,
            )
        except Exception as exc:
            raise GenerationOperationError(
                _safe_error_code(exc),
                "The vector generation could not be verified; activation was not performed.",
            ) from None

        with self._sessions.begin() as session:
            state = lock_semantic_index_state(session)
            row = session.get(EmbeddingGenerationRow, generation_id)
            if row is None:
                raise GenerationOperationError(
                    "generation_missing",
                    "The requested generation does not exist.",
                )
            row.expected_page_count = expected_count
            row.indexed_page_count = verification.verified_page_count
            row.updated_at = datetime.now(UTC)
            if not verification.complete:
                return verification
            if state.page_epoch != page_epoch:
                return GenerationVerification(
                    expected_page_count=expected_count,
                    verified_page_count=verification.verified_page_count,
                    missing_page_ids=verification.missing_page_ids,
                    stale_page_ids=verification.stale_page_ids,
                    blocked_reason="page_snapshot_changed",
                )
            current_digest, current_expected = self._snapshot(session, row)
            if current_digest != page_digest or current_expected != expected:
                return GenerationVerification(
                    expected_page_count=expected_count,
                    verified_page_count=verification.verified_page_count,
                    missing_page_ids=verification.missing_page_ids,
                    stale_page_ids=verification.stale_page_ids,
                    blocked_reason="page_snapshot_changed",
                )
            pending = session.scalar(
                select(func.count())
                .select_from(EmbeddingIndexJob)
                .where(
                    EmbeddingIndexJob.generation_id == generation_id,
                    EmbeddingIndexJob.status != "completed",
                )
            )
            if pending:
                return GenerationVerification(
                    expected_page_count=expected_count,
                    verified_page_count=verification.verified_page_count,
                    blocked_reason="index_jobs_pending",
                )
            previous_active_id = state.active_generation_id
            if previous_active_id == generation_id:
                row.state = "active"
                return verification
            if (
                state.staging_generation_id != generation_id
                and state.rollback_generation_id != generation_id
            ):
                raise GenerationOperationError(
                    "generation_not_activatable",
                    "Only the staged or designated rollback generation can be activated.",
                )
            if previous_active_id is not None:
                previous = session.get(EmbeddingGenerationRow, previous_active_id)
                if previous is not None:
                    previous.state = "retained"
                    previous.updated_at = datetime.now(UTC)
            if state.rollback_generation_id is not None:
                old_rollback = session.get(
                    EmbeddingGenerationRow,
                    state.rollback_generation_id,
                )
                if old_rollback is not None and old_rollback.id != previous_active_id:
                    old_rollback.state = "retained"
                    old_rollback.updated_at = datetime.now(UTC)
            state.active_generation_id = generation_id
            state.rollback_generation_id = previous_active_id
            if state.staging_generation_id == generation_id:
                state.staging_generation_id = None
            row.state = "active"
            row.failure_code = None
            row.indexed_page_count = expected_count
            row.updated_at = datetime.now(UTC)
            state.updated_at = datetime.now(UTC)
        return verification

    def rollback(self) -> GenerationVerification:
        with self._sessions() as session:
            state = session.get(SemanticIndexState, 1)
            if state is None or state.rollback_generation_id is None:
                raise GenerationOperationError(
                    "rollback_unavailable",
                    "No retained rollback generation is designated.",
                )
            generation_id = state.rollback_generation_id
        return self.activate_if_ready(generation_id)

    def discard_staging(self) -> str:
        with self._sessions.begin() as session:
            state = lock_semantic_index_state(session)
            generation_id = state.staging_generation_id
            if generation_id is None:
                raise GenerationOperationError(
                    "staging_generation_missing",
                    "There is no staged generation to discard.",
                )
            row = session.get(EmbeddingGenerationRow, generation_id)
            if row is None:
                raise GenerationOperationError(
                    "generation_missing",
                    "The staged generation metadata is missing.",
                )
            processing = session.scalar(
                select(func.count())
                .select_from(EmbeddingIndexJob)
                .where(
                    EmbeddingIndexJob.generation_id == generation_id,
                    EmbeddingIndexJob.status == "processing",
                )
            )
            if processing:
                raise GenerationOperationError(
                    "generation_jobs_active",
                    "Wait for leased indexing jobs to finish before discarding the generation.",
                )
            state.staging_generation_id = None
            row.state = "failed"
            row.failure_code = "generation_discarded"
            row.updated_at = datetime.now(UTC)
        return generation_id

    def retry_failed(self, generation_id: str | None = None) -> tuple[int, int]:
        now = datetime.now(UTC)
        with self._sessions.begin() as session:
            state = lock_semantic_index_state(session)
            if generation_id is not None and (
                len(generation_id) != 32
                or any(char not in "0123456789abcdef" for char in generation_id)
            ):
                raise GenerationOperationError("invalid_generation_id", "Generation ID is invalid.")
            if (
                generation_id is not None
                and session.get(
                    EmbeddingGenerationRow,
                    generation_id,
                )
                is None
            ):
                raise GenerationOperationError(
                    "generation_missing",
                    "The requested generation does not exist.",
                )
            managed = {
                item
                for item in (
                    state.active_generation_id,
                    state.staging_generation_id,
                    state.rollback_generation_id,
                )
                if item is not None
            }
            if generation_id is None:
                selected_ids = managed
            else:
                selected_ids = {generation_id}
            if not selected_ids:
                return 0, 0
            index_jobs = tuple(
                session.scalars(
                    select(EmbeddingIndexJob).where(
                        EmbeddingIndexJob.generation_id.in_(selected_ids),
                        EmbeddingIndexJob.status == "failed",
                    )
                )
            )
            cleanup_jobs = tuple(
                session.scalars(
                    select(EmbeddingCleanupOutbox).where(
                        EmbeddingCleanupOutbox.generation_id.in_(selected_ids),
                        EmbeddingCleanupOutbox.status == "failed",
                    )
                )
            )
            for job in index_jobs:
                job.status = "queued"
                job.attempt_count = 0
                job.error_code = None
                job.available_at = now
                job.updated_at = now
            for job in cleanup_jobs:
                job.status = "queued"
                job.attempt_count = 0
                job.error_code = None
                job.available_at = now
                job.updated_at = now
            return len(index_jobs), len(cleanup_jobs)

    def status(self) -> tuple[GenerationSummary, ...]:
        with self._sessions() as session:
            state = session.get(SemanticIndexState, 1)
            rows = tuple(
                session.scalars(
                    select(EmbeddingGenerationRow).order_by(
                        EmbeddingGenerationRow.created_at,
                        EmbeddingGenerationRow.id,
                    )
                )
            )
            pointers = {
                "active": state.active_generation_id if state is not None else None,
                "staging": state.staging_generation_id if state is not None else None,
                "rollback": state.rollback_generation_id if state is not None else None,
            }
            return tuple(
                GenerationSummary(
                    id=row.id,
                    embedding_provider=row.embedding_provider,
                    embedding_model=row.embedding_model,
                    embedding_dimension=row.embedding_dimension,
                    vector_store_provider=row.vector_store_provider,
                    state=row.state,
                    expected_page_count=row.expected_page_count,
                    indexed_page_count=row.indexed_page_count,
                    active=pointers["active"] == row.id,
                    staging=pointers["staging"] == row.id,
                    rollback=pointers["rollback"] == row.id,
                )
                for row in rows
            )

    def prune(self, generation_id: str) -> None:
        with self._sessions.begin() as session:
            state = lock_semantic_index_state(session)
            if generation_id in {
                state.active_generation_id,
                state.staging_generation_id,
                state.rollback_generation_id,
            }:
                raise GenerationOperationError(
                    "generation_protected",
                    "Active, staged, and rollback generations cannot be pruned.",
                )
            row = session.get(EmbeddingGenerationRow, generation_id)
            if row is None or row.state == "pruned":
                raise GenerationOperationError(
                    "generation_missing",
                    "The requested generation does not exist or is already pruned.",
                )
            pending_cleanup = session.scalar(
                select(func.count())
                .select_from(EmbeddingCleanupOutbox)
                .where(
                    EmbeddingCleanupOutbox.generation_id == generation_id,
                    EmbeddingCleanupOutbox.status != "completed",
                )
            )
            if pending_cleanup:
                raise GenerationOperationError(
                    "generation_cleanup_pending",
                    "Finish or resolve queued vector cleanup before pruning this generation.",
                )
            row.state = "deleting"
            row.updated_at = datetime.now(UTC)
            generation = _to_generation(row)
        try:
            self._providers.vector_store(generation).delete_generation(generation)
        except Exception as exc:
            raise GenerationOperationError(
                _safe_error_code(exc),
                "Vector generation cleanup failed; resolve the provider issue and retry pruning.",
            ) from None
        with self._sessions.begin() as session:
            row = session.get(EmbeddingGenerationRow, generation_id)
            if row is None:
                raise GenerationOperationError(
                    "generation_missing",
                    "Generation metadata disappeared during pruning.",
                )
            session.query(EmbeddingCleanupOutbox).filter_by(generation_id=generation_id).delete(
                synchronize_session=False
            )
            session.query(EmbeddingIndexJob).filter_by(generation_id=generation_id).delete(
                synchronize_session=False
            )
            row.state = "pruned"
            row.failure_code = None
            row.indexed_page_count = 0
            row.updated_at = datetime.now(UTC)

    def _configured_identity(self):
        provider = self._settings.embedding_provider
        model = self._settings.embedding_model
        dimension = self._settings.embedding_dimension
        if model is None or dimension is None:
            raise GenerationOperationError(
                "embedding_unconfigured",
                "Embedding model and dimension must be configured.",
            )
        from app.embeddings.contracts import EmbeddingIdentity

        endpoint = self._settings.ollama_url.rstrip("/") if provider == "ollama" else None
        device = self._settings.embedding_device if provider == "sentence-transformers" else None
        identity = EmbeddingIdentity(
            provider=provider,
            model=model,
            dimension=dimension,
            endpoint=endpoint,
            device=device,
        )
        resolved = self._providers.embedding(identity).identity
        if resolved != identity:
            raise GenerationOperationError(
                "embedding_identity_mismatch",
                "Embedding provider identity does not match configured model settings.",
            )
        return identity

    @staticmethod
    def _expected_count(session: Session, generation: EmbeddingGenerationRow) -> int:
        pages = tuple(
            session.scalars(
                select(DocumentPage).join(Document).where(Document.status == "completed")
            )
        )
        expected: list[tuple[str, str]] = []
        grouped: dict[str, list[DocumentPage]] = {}
        for page in pages:
            grouped.setdefault(page.document_id, []).append(page)
        for document_pages in grouped.values():
            _digest, manifest = document_page_manifest(
                tuple(sorted(document_pages, key=lambda page: page.page_number)),
                generation.preprocessing_version,
            )
            expected.extend(manifest)
        return len(expected)

    @staticmethod
    def _snapshot(
        session: Session,
        generation: EmbeddingGenerationRow,
    ) -> tuple[str, tuple[tuple[str, str], ...]]:
        pages = tuple(
            session.scalars(
                select(DocumentPage)
                .join(Document)
                .where(Document.status == "completed")
                .order_by(DocumentPage.document_id, DocumentPage.page_number)
            )
        )
        digest = hashlib.sha256()
        expected: list[tuple[str, str]] = []
        grouped: dict[str, list[DocumentPage]] = {}
        for page in pages:
            grouped.setdefault(page.document_id, []).append(page)
        for document_id in sorted(grouped):
            page_digest, manifest = document_page_manifest(
                tuple(grouped[document_id]),
                generation.preprocessing_version,
            )
            digest.update(document_id.encode("ascii"))
            digest.update(b"\0")
            digest.update(page_digest.encode("ascii"))
            digest.update(b"\n")
            expected.extend(manifest)
        return digest.hexdigest(), tuple(expected)

    def _mark_generation_failure(self, generation_id: str, code: str) -> None:
        with self._sessions.begin() as session:
            row = session.get(EmbeddingGenerationRow, generation_id)
            if row is not None:
                row.state = "failed"
                row.failure_code = code
                row.updated_at = datetime.now(UTC)


def _to_generation(row: EmbeddingGenerationRow) -> EmbeddingGeneration:
    from app.embeddings.contracts import EmbeddingIdentity

    return EmbeddingGeneration(
        id=row.id,
        identity=EmbeddingIdentity(
            provider=row.embedding_provider,
            model=row.embedding_model,
            dimension=row.embedding_dimension,
            normalization=row.normalization,
            preprocessing_version=row.preprocessing_version,
            endpoint=row.embedding_endpoint,
            device=row.embedding_device,
        ),
        vector_store=row.vector_store_provider,
        state=row.state,
        index_strategy=row.index_strategy,
        created_at=row.created_at.isoformat(),
        vector_store_endpoint=row.vector_store_endpoint,
    )


def _profile_fingerprint(identity, vector_store: str, vector_endpoint: str | None) -> str:
    profile = {
        "embedding": {
            "provider": identity.provider,
            "model": identity.model,
            "dimension": identity.dimension,
            "normalization": identity.normalization,
            "preprocessing_version": identity.preprocessing_version,
            "endpoint": identity.endpoint,
            "device": identity.device,
        },
        "vector_store": vector_store,
        "vector_endpoint": vector_endpoint,
    }
    return hashlib.sha256(
        json.dumps(profile, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _safe_error_code(error: Exception) -> str:
    value = getattr(error, "code", "generation_operation_failed")
    if not isinstance(value, str) or not value.replace("_", "").isalnum():
        return "generation_operation_failed"
    return value[:100]
