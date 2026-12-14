"""add background jobs

Revision ID: 4f6b2a10c311
Revises: 0d55ede0eb27
Create Date: 2026-07-31
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "4f6b2a10c311"
down_revision: str | None = "0d55ede0eb27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "background_jobs",
        sa.Column(
            "job_type",
            sa.Enum(
                "document_ingest",
                "document_reindex",
                "document_delete",
                name="background_job_type",
            ),
            nullable=False,
        ),
        sa.Column("target_id", sa.String(length=36), nullable=False),
        sa.Column("partition_id", sa.String(length=36), nullable=True),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "queued",
                "running",
                "retry_wait",
                "completed",
                "failed",
                name="background_job_status",
            ),
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(length=100), nullable=True),
        sa.Column("error_message", sa.String(length=500), nullable=True),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_background_jobs_status_available",
        "background_jobs",
        ["status", "available_at"],
        unique=False,
    )
    op.create_index(
        "ix_background_jobs_target_id",
        "background_jobs",
        ["target_id"],
        unique=False,
    )
    op.create_index(
        "ix_background_jobs_partition_id",
        "background_jobs",
        ["partition_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_background_jobs_partition_id", table_name="background_jobs")
    op.drop_index("ix_background_jobs_target_id", table_name="background_jobs")
    op.drop_index("ix_background_jobs_status_available", table_name="background_jobs")
    op.drop_table("background_jobs")
