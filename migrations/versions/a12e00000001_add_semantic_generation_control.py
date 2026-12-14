"""Add semantic generation control plane and pgvector extension.

Revision ID: a12e00000001
Revises: 78b4b12fc9a1
Create Date: 2026-12-14
"""

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "a12e00000001"
down_revision: str | None = "78b4b12fc9a1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "embedding_generations",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("profile_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("embedding_provider", sa.String(length=32), nullable=False),
        sa.Column("embedding_model", sa.String(length=256), nullable=False),
        sa.Column("embedding_dimension", sa.Integer(), nullable=False),
        sa.Column("embedding_endpoint", sa.String(length=2048), nullable=True),
        sa.Column("embedding_device", sa.String(length=16), nullable=True),
        sa.Column("normalization", sa.String(length=16), nullable=False),
        sa.Column("preprocessing_version", sa.Integer(), nullable=False),
        sa.Column("vector_store_provider", sa.String(length=16), nullable=False),
        sa.Column("vector_store_endpoint", sa.String(length=2048), nullable=True),
        sa.Column("index_strategy", sa.String(length=32), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("expected_page_count", sa.Integer(), nullable=False),
        sa.Column("indexed_page_count", sa.Integer(), nullable=False),
        sa.Column("failure_code", sa.String(length=100), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "state IN ('provisioning', 'indexing', 'verifying', 'active', "
            "'retained', 'failed', 'deleting', 'pruned')",
            name="ck_embedding_generations_state",
        ),
        sa.CheckConstraint(
            "embedding_provider IN ('sentence-transformers', 'openai', 'ollama')",
            name="ck_embedding_generations_provider",
        ),
        sa.CheckConstraint(
            "vector_store_provider IN ('pgvector', 'qdrant')",
            name="ck_embedding_generations_vector_store",
        ),
        sa.CheckConstraint("embedding_dimension > 0", name="ck_embedding_generations_dimension"),
        sa.CheckConstraint(
            "index_strategy IN ('hnsw_vector', 'hnsw_halfvec', 'qdrant_hnsw')",
            name="ck_embedding_generations_index_strategy",
        ),
        sa.CheckConstraint(
            "expected_page_count >= 0 AND indexed_page_count >= 0",
            name="ck_embedding_generations_page_counts",
        ),
        sa.CheckConstraint("length(id) = 32", name="ck_embedding_generations_id_length"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_embedding_generations_state_updated",
        "embedding_generations",
        ["state", "updated_at"],
    )
    op.create_index(
        "ix_embedding_generations_profile",
        "embedding_generations",
        ["profile_fingerprint"],
    )

    op.create_table(
        "semantic_index_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("active_generation_id", sa.String(length=32), nullable=True),
        sa.Column("staging_generation_id", sa.String(length=32), nullable=True),
        sa.Column("rollback_generation_id", sa.String(length=32), nullable=True),
        sa.Column("page_epoch", sa.Integer(), nullable=False),
        sa.Column("lock_epoch", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_semantic_index_state_singleton"),
        sa.CheckConstraint("page_epoch >= 0", name="ck_semantic_index_state_epoch"),
        sa.ForeignKeyConstraint(
            ["active_generation_id"],
            ["embedding_generations.id"],
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["staging_generation_id"],
            ["embedding_generations.id"],
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["rollback_generation_id"],
            ["embedding_generations.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.bulk_insert(
        sa.table(
            "semantic_index_state",
            sa.column("id", sa.Integer()),
            sa.column("active_generation_id", sa.String()),
            sa.column("staging_generation_id", sa.String()),
            sa.column("rollback_generation_id", sa.String()),
            sa.column("page_epoch", sa.Integer()),
            sa.column("lock_epoch", sa.Integer()),
            sa.column("updated_at", sa.DateTime(timezone=True)),
        ),
        [
            {
                "id": 1,
                "active_generation_id": None,
                "staging_generation_id": None,
                "rollback_generation_id": None,
                "page_epoch": 0,
                "lock_epoch": 0,
                "updated_at": datetime.now(UTC),
            }
        ],
    )

    op.create_table(
        "embedding_index_jobs",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("generation_id", sa.String(length=32), nullable=False),
        sa.Column("document_id", sa.String(length=32), nullable=False),
        sa.Column("target_page_epoch", sa.Integer(), nullable=False),
        sa.Column("target_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("indexed_page_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(length=100), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("worker_id", sa.String(length=32), nullable=True),
        sa.Column("claim_token", sa.String(length=32), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued', 'processing', 'completed', 'failed')",
            name="ck_embedding_index_jobs_status",
        ),
        sa.CheckConstraint("attempt_count >= 0", name="ck_embedding_index_jobs_attempt_count"),
        sa.CheckConstraint(
            "indexed_page_count >= 0",
            name="ck_embedding_index_jobs_page_count",
        ),
        sa.CheckConstraint(
            "(status = 'processing' AND lease_expires_at IS NOT NULL AND worker_id IS NOT NULL) "
            "OR (status != 'processing' AND lease_expires_at IS NULL AND worker_id IS NULL)",
            name="ck_embedding_index_jobs_lease",
        ),
        sa.CheckConstraint(
            "(status = 'failed' AND error_code IS NOT NULL) "
            "OR (status != 'failed' AND error_code IS NULL)",
            name="ck_embedding_index_jobs_error",
        ),
        sa.CheckConstraint(
            "status != 'completed' OR completed_at IS NOT NULL",
            name="ck_embedding_index_jobs_completed",
        ),
        sa.ForeignKeyConstraint(
            ["generation_id"],
            ["embedding_generations.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "generation_id",
            "document_id",
            name="uq_embedding_index_jobs_generation_document",
        ),
    )
    op.create_index(
        "ix_embedding_index_jobs_status_created",
        "embedding_index_jobs",
        ["status", "created_at"],
    )
    op.create_index(
        "ix_embedding_index_jobs_status_lease",
        "embedding_index_jobs",
        ["status", "lease_expires_at"],
    )

    op.create_table(
        "embedding_cleanup_outbox",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("generation_id", sa.String(length=32), nullable=False),
        sa.Column("document_id", sa.String(length=32), nullable=False),
        sa.Column("operation", sa.String(length=20), nullable=False),
        sa.Column("page_ids_json", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("worker_id", sa.String(length=32), nullable=True),
        sa.Column("claim_token", sa.String(length=32), nullable=True),
        sa.Column("error_code", sa.String(length=100), nullable=True),
        sa.CheckConstraint(
            "operation IN ('delete_pages', 'delete_document')",
            name="ck_embedding_cleanup_outbox_operation",
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'processing', 'completed', 'failed')",
            name="ck_embedding_cleanup_outbox_status",
        ),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_embedding_cleanup_outbox_attempt_count",
        ),
        sa.CheckConstraint(
            "(status = 'processing' AND lease_expires_at IS NOT NULL AND worker_id IS NOT NULL) "
            "OR (status != 'processing' AND lease_expires_at IS NULL AND worker_id IS NULL)",
            name="ck_embedding_cleanup_outbox_lease",
        ),
        sa.CheckConstraint(
            "(status = 'failed' AND error_code IS NOT NULL) "
            "OR (status != 'failed' AND error_code IS NULL)",
            name="ck_embedding_cleanup_outbox_error",
        ),
        sa.ForeignKeyConstraint(
            ["generation_id"],
            ["embedding_generations.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_embedding_cleanup_outbox_status_created",
        "embedding_cleanup_outbox",
        ["status", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_embedding_cleanup_outbox_status_created",
        table_name="embedding_cleanup_outbox",
    )
    op.drop_table("embedding_cleanup_outbox")
    op.drop_index("ix_embedding_index_jobs_status_lease", table_name="embedding_index_jobs")
    op.drop_index("ix_embedding_index_jobs_status_created", table_name="embedding_index_jobs")
    op.drop_table("embedding_index_jobs")
    op.drop_table("semantic_index_state")
    op.drop_index("ix_embedding_generations_profile", table_name="embedding_generations")
    op.drop_index(
        "ix_embedding_generations_state_updated",
        table_name="embedding_generations",
    )
    op.drop_table("embedding_generations")
