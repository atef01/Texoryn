"""Add durable document processing jobs

Revision ID: 78b4b12fc9a1
Revises: 3ee3d0d4b8dd
Create Date: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "78b4b12fc9a1"
down_revision: str | None = "3ee3d0d4b8dd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    sqlite = op.get_bind().dialect.name == "sqlite"
    op.create_table(
        "processing_jobs",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("document_id", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(length=100), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("worker_id", sa.String(length=32), nullable=True),
        sa.CheckConstraint(
            "length(id) = 32" if sqlite else "id ~ '^[0-9a-f]{32}$'",
            name="ck_processing_jobs_id_uuid_hex",
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'processing', 'completed', 'failed')",
            name="ck_processing_jobs_status",
        ),
        sa.CheckConstraint("attempt_count >= 0", name="ck_processing_jobs_attempt_count"),
        sa.CheckConstraint(
            "(status = 'failed' AND error_code IS NOT NULL) "
            "OR (status != 'failed' AND error_code IS NULL)",
            name="ck_processing_jobs_error_code_status",
        ),
        sa.CheckConstraint(
            "(status = 'processing' AND lease_expires_at IS NOT NULL AND worker_id IS NOT NULL) "
            "OR (status != 'processing' AND lease_expires_at IS NULL AND worker_id IS NULL)",
            name="ck_processing_jobs_lease_status",
        ),
        sa.CheckConstraint(
            "status != 'completed' OR completed_at IS NOT NULL",
            name="ck_processing_jobs_completed_at",
        ),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("document_id", name="uq_processing_jobs_document"),
    )
    op.create_index(
        "ix_processing_jobs_status_created",
        "processing_jobs",
        ["status", "created_at"],
    )
    op.create_index(
        "ix_processing_jobs_status_lease",
        "processing_jobs",
        ["status", "lease_expires_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_processing_jobs_status_lease", table_name="processing_jobs")
    op.drop_index("ix_processing_jobs_status_created", table_name="processing_jobs")
    op.drop_table("processing_jobs")
