"""SQLAlchemy document and extracted-page schema."""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utc_now() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """Persist UTC instants and return timezone-aware values with SQLite."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must be timezone-aware")
        utc_value = value.astimezone(UTC)
        return utc_value.replace(tzinfo=None) if dialect.name == "sqlite" else utc_value

    def process_result_value(self, value: datetime | None, _dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class Base(DeclarativeBase):
    """Base metadata for application persistence and Alembic migrations."""


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint("length(id) = 32", name="ck_documents_id_uuid_hex").ddl_if(
            dialect="sqlite"
        ),
        CheckConstraint("id ~ '^[0-9a-f]{32}$'", name="ck_documents_id_uuid_hex").ddl_if(
            dialect="postgresql"
        ),
        CheckConstraint("file_size > 0", name="ck_documents_file_size_positive"),
        CheckConstraint("length(sha256) = 64", name="ck_documents_sha256_length"),
        CheckConstraint(
            "sha256 NOT GLOB '*[^0-9a-f]*'",
            name="ck_documents_sha256_hex",
        ).ddl_if(dialect="sqlite"),
        CheckConstraint(
            "sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_documents_sha256_hex",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "length(storage_key) = 32 AND storage_key NOT GLOB '*[^0-9a-f]*'",
            name="ck_documents_storage_key",
        ).ddl_if(dialect="sqlite"),
        CheckConstraint(
            "storage_key ~ '^[0-9a-f]{32}$'",
            name="ck_documents_storage_key",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "page_count IS NULL OR page_count > 0",
            name="ck_documents_page_count_positive",
        ),
        CheckConstraint(
            "status IN ('uploaded', 'queued', 'processing', 'completed', 'failed')",
            name="ck_documents_status",
        ),
        CheckConstraint(
            "language IN ('ar', 'fr', 'en', 'auto')",
            name="ck_documents_language",
        ),
        CheckConstraint(
            "extractor IS NULL OR extractor IN ('text_layer', 'ocr', 'mixed')",
            name="ck_documents_extractor",
        ),
        CheckConstraint(
            "(status = 'failed' AND error_code IS NOT NULL) "
            "OR (status != 'failed' AND error_code IS NULL)",
            name="ck_documents_error_code_status",
        ),
        CheckConstraint(
            "status != 'completed' OR "
            "(page_count IS NOT NULL AND extractor IS NOT NULL AND processed_at IS NOT NULL)",
            name="ck_documents_completed_metadata",
        ),
        Index("ix_documents_status_created", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        default=lambda: uuid4().hex,
    )
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_key: Mapped[str] = mapped_column(
        String(32),
        unique=True,
        nullable=False,
        default=lambda: uuid4().hex,
    )
    content_type: Mapped[str] = mapped_column(String(127), nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="uploaded")
    page_count: Mapped[int | None] = mapped_column(Integer)
    language: Mapped[str] = mapped_column(String(8), nullable=False, default="auto")
    extractor: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )
    processed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    error_code: Mapped[str | None] = mapped_column(String(100))


class DocumentPage(Base):
    __tablename__ = "document_pages"
    __table_args__ = (
        CheckConstraint("length(id) = 32", name="ck_document_pages_id_uuid_hex").ddl_if(
            dialect="sqlite"
        ),
        CheckConstraint("id ~ '^[0-9a-f]{32}$'", name="ck_document_pages_id_uuid_hex").ddl_if(
            dialect="postgresql"
        ),
        CheckConstraint("page_number >= 1", name="ck_document_pages_page_number"),
        CheckConstraint(
            "language IN ('ar', 'fr', 'en', 'auto')",
            name="ck_document_pages_language",
        ),
        CheckConstraint(
            "extractor IN ('text_layer', 'ocr')",
            name="ck_document_pages_extractor",
        ),
        UniqueConstraint(
            "document_id",
            "page_number",
            name="uq_document_pages_document_page",
        ),
        Index("ix_document_pages_document_language", "document_id", "language"),
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        default=lambda: uuid4().hex,
    )
    document_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    page_number: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    text_norm: Mapped[str] = mapped_column(Text, nullable=False)
    language: Mapped[str] = mapped_column(String(8), nullable=False)
    extractor: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
    )


class ProcessingJob(Base):
    __tablename__ = "processing_jobs"
    __table_args__ = (
        CheckConstraint("length(id) = 32", name="ck_processing_jobs_id_uuid_hex").ddl_if(
            dialect="sqlite"
        ),
        CheckConstraint("id ~ '^[0-9a-f]{32}$'", name="ck_processing_jobs_id_uuid_hex").ddl_if(
            dialect="postgresql"
        ),
        CheckConstraint(
            "status IN ('queued', 'processing', 'completed', 'failed')",
            name="ck_processing_jobs_status",
        ),
        CheckConstraint("attempt_count >= 0", name="ck_processing_jobs_attempt_count"),
        CheckConstraint(
            "(status = 'failed' AND error_code IS NOT NULL) "
            "OR (status != 'failed' AND error_code IS NULL)",
            name="ck_processing_jobs_error_code_status",
        ),
        CheckConstraint(
            "(status = 'processing' AND lease_expires_at IS NOT NULL AND worker_id IS NOT NULL) "
            "OR (status != 'processing' AND lease_expires_at IS NULL AND worker_id IS NULL)",
            name="ck_processing_jobs_lease_status",
        ),
        CheckConstraint(
            "status != 'completed' OR completed_at IS NOT NULL",
            name="ck_processing_jobs_completed_at",
        ),
        UniqueConstraint("document_id", name="uq_processing_jobs_document"),
        Index("ix_processing_jobs_status_created", "status", "created_at"),
        Index("ix_processing_jobs_status_lease", "status", "lease_expires_at"),
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        default=lambda: uuid4().hex,
    )
    document_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    error_code: Mapped[str | None] = mapped_column(String(100))
    lease_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    worker_id: Mapped[str | None] = mapped_column(String(32))


class EmbeddingGenerationRow(Base):
    """Relational control-plane metadata for one isolated vector generation."""

    __tablename__ = "embedding_generations"
    __table_args__ = (
        CheckConstraint(
            "state IN ('provisioning', 'indexing', 'verifying', 'active', "
            "'retained', 'failed', 'deleting', 'pruned')",
            name="ck_embedding_generations_state",
        ),
        CheckConstraint(
            "embedding_provider IN ('sentence-transformers', 'openai', 'ollama')",
            name="ck_embedding_generations_provider",
        ),
        CheckConstraint(
            "vector_store_provider IN ('pgvector', 'qdrant')",
            name="ck_embedding_generations_vector_store",
        ),
        CheckConstraint("embedding_dimension > 0", name="ck_embedding_generations_dimension"),
        CheckConstraint(
            "index_strategy IN ('hnsw_vector', 'hnsw_halfvec', 'qdrant_hnsw')",
            name="ck_embedding_generations_index_strategy",
        ),
        CheckConstraint(
            "expected_page_count >= 0 AND indexed_page_count >= 0",
            name="ck_embedding_generations_page_counts",
        ),
        CheckConstraint("length(id) = 32", name="ck_embedding_generations_id_length"),
        Index("ix_embedding_generations_state_updated", "state", "updated_at"),
        Index("ix_embedding_generations_profile", "profile_fingerprint"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    profile_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding_provider: Mapped[str] = mapped_column(String(32), nullable=False)
    embedding_model: Mapped[str] = mapped_column(String(256), nullable=False)
    embedding_dimension: Mapped[int] = mapped_column(Integer, nullable=False)
    embedding_endpoint: Mapped[str | None] = mapped_column(String(2048))
    embedding_device: Mapped[str | None] = mapped_column(String(16))
    normalization: Mapped[str] = mapped_column(String(16), nullable=False)
    preprocessing_version: Mapped[int] = mapped_column(Integer, nullable=False)
    vector_store_provider: Mapped[str] = mapped_column(String(16), nullable=False)
    vector_store_endpoint: Mapped[str | None] = mapped_column(String(2048))
    index_strategy: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    expected_page_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    indexed_page_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failure_code: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class SemanticIndexState(Base):
    """Singleton lock, generation pointers, and page mutation epoch."""

    __tablename__ = "semantic_index_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_semantic_index_state_singleton"),
        CheckConstraint("page_epoch >= 0", name="ck_semantic_index_state_epoch"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    active_generation_id: Mapped[str | None] = mapped_column(
        String(32),
        ForeignKey("embedding_generations.id", ondelete="SET NULL"),
    )
    staging_generation_id: Mapped[str | None] = mapped_column(
        String(32),
        ForeignKey("embedding_generations.id", ondelete="SET NULL"),
    )
    rollback_generation_id: Mapped[str | None] = mapped_column(
        String(32),
        ForeignKey("embedding_generations.id", ondelete="SET NULL"),
    )
    page_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lock_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class EmbeddingIndexJob(Base):
    """Durable, leased per-document indexing work independent of parser jobs."""

    __tablename__ = "embedding_index_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'processing', 'completed', 'failed')",
            name="ck_embedding_index_jobs_status",
        ),
        CheckConstraint("attempt_count >= 0", name="ck_embedding_index_jobs_attempt_count"),
        CheckConstraint(
            "indexed_page_count >= 0",
            name="ck_embedding_index_jobs_page_count",
        ),
        CheckConstraint(
            "(status = 'processing' AND lease_expires_at IS NOT NULL AND worker_id IS NOT NULL) "
            "OR (status != 'processing' AND lease_expires_at IS NULL AND worker_id IS NULL)",
            name="ck_embedding_index_jobs_lease",
        ),
        CheckConstraint(
            "(status = 'failed' AND error_code IS NOT NULL) "
            "OR (status != 'failed' AND error_code IS NULL)",
            name="ck_embedding_index_jobs_error",
        ),
        CheckConstraint(
            "status != 'completed' OR completed_at IS NOT NULL",
            name="ck_embedding_index_jobs_completed",
        ),
        UniqueConstraint(
            "generation_id",
            "document_id",
            name="uq_embedding_index_jobs_generation_document",
        ),
        ForeignKeyConstraint(
            ["generation_id"],
            ["embedding_generations.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        Index("ix_embedding_index_jobs_status_created", "status", "created_at"),
        Index("ix_embedding_index_jobs_status_lease", "status", "lease_expires_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    generation_id: Mapped[str] = mapped_column(String(32), nullable=False)
    document_id: Mapped[str] = mapped_column(String(32), nullable=False)
    target_page_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    target_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    available_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    indexed_page_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    error_code: Mapped[str | None] = mapped_column(String(100))
    lease_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    worker_id: Mapped[str | None] = mapped_column(String(32))
    claim_token: Mapped[str | None] = mapped_column(String(32))


class EmbeddingCleanupOutbox(Base):
    """Durable delete events for vector providers outside relational transactions."""

    __tablename__ = "embedding_cleanup_outbox"
    __table_args__ = (
        CheckConstraint(
            "operation IN ('delete_pages', 'delete_document')",
            name="ck_embedding_cleanup_outbox_operation",
        ),
        CheckConstraint(
            "status IN ('queued', 'processing', 'completed', 'failed')",
            name="ck_embedding_cleanup_outbox_status",
        ),
        CheckConstraint("attempt_count >= 0", name="ck_embedding_cleanup_outbox_attempt_count"),
        CheckConstraint(
            "(status = 'processing' AND lease_expires_at IS NOT NULL AND worker_id IS NOT NULL) "
            "OR (status != 'processing' AND lease_expires_at IS NULL AND worker_id IS NULL)",
            name="ck_embedding_cleanup_outbox_lease",
        ),
        CheckConstraint(
            "(status = 'failed' AND error_code IS NOT NULL) "
            "OR (status != 'failed' AND error_code IS NULL)",
            name="ck_embedding_cleanup_outbox_error",
        ),
        ForeignKeyConstraint(
            ["generation_id"],
            ["embedding_generations.id"],
            ondelete="RESTRICT",
        ),
        Index("ix_embedding_cleanup_outbox_status_created", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    generation_id: Mapped[str] = mapped_column(String(32), nullable=False)
    document_id: Mapped[str] = mapped_column(String(32), nullable=False)
    operation: Mapped[str] = mapped_column(String(20), nullable=False)
    page_ids_json: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    available_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    lease_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    worker_id: Mapped[str | None] = mapped_column(String(32))
    claim_token: Mapped[str | None] = mapped_column(String(32))
    error_code: Mapped[str | None] = mapped_column(String(100))
