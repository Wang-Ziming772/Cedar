"""Add durable verification runs, events, steps, and report revisions."""

import sqlalchemy as sa

from alembic import op

revision = "cedar_runs_02"
down_revision = "cedar_sources_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "verification_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "partition_id",
            sa.String(36),
            sa.ForeignKey("partitions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_by",
            sa.String(36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("operation", sa.String(16), nullable=False),
        sa.Column("client_request_id", sa.String(100), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("inputs", sa.JSON(), nullable=False),
        sa.Column("executor_version", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("progress", sa.JSON(), nullable=False),
        sa.Column("budget", sa.JSON(), nullable=False),
        sa.Column("quality", sa.String(16)),
        sa.Column("stop_reason", sa.String(100)),
        sa.Column("error_code", sa.String(100)),
        sa.Column("artifact_id", sa.String(36)),
        sa.Column("artifact_revision", sa.Integer()),
        sa.Column("event_sequence", sa.Integer(), nullable=False),
        sa.Column("lease_generation", sa.Integer(), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("accounted_at", sa.DateTime(timezone=True)),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "partition_id",
            "created_by",
            "operation",
            "client_request_id",
            name="uq_verification_request",
        ),
    )
    op.create_index(
        "ix_verification_dispatch",
        "verification_runs",
        ["status", "lease_expires_at", "created_at"],
    )
    op.create_table(
        "verification_events",
        sa.Column(
            "run_id",
            sa.String(36),
            sa.ForeignKey("verification_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("sequence", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "verification_steps",
        sa.Column(
            "run_id",
            sa.String(36),
            sa.ForeignKey("verification_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("outbound", sa.String(16)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reservations", sa.JSON(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("result", sa.JSON(none_as_null=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "verification_artifacts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "partition_id",
            sa.String(36),
            sa.ForeignKey("partitions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_by",
            sa.String(36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("current_revision", sa.Integer(), nullable=False),
        sa.Column("last_revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_verification_artifact_owner",
        "verification_artifacts",
        ["partition_id", "created_by"],
    )
    op.create_table(
        "verification_artifact_revisions",
        sa.Column(
            "artifact_id",
            sa.String(36),
            sa.ForeignKey("verification_artifacts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("parent_revision", sa.Integer()),
        sa.Column(
            "run_id",
            sa.String(36),
            sa.ForeignKey("verification_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_by",
            sa.String(36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("report", sa.JSON(), nullable=False),
        sa.Column("quality", sa.String(16), nullable=False),
        sa.Column("source_version_ids", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("verification_artifact_revisions")
    op.drop_index("ix_verification_artifact_owner", table_name="verification_artifacts")
    op.drop_table("verification_artifacts")
    op.drop_table("verification_steps")
    op.drop_table("verification_events")
    op.drop_index("ix_verification_dispatch", table_name="verification_runs")
    op.drop_table("verification_runs")
