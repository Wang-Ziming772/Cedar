"""Add versioned evidence and search generations.

Revision ID: cedar_sources_01
Revises: 4f6b2a10c311
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "cedar_sources_01"
down_revision: str | None = "4f6b2a10c311"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _id() -> sa.Column:
    return sa.Column("id", sa.String(36), primary_key=True)


def _reference(name: str, table: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(
        name,
        sa.String(36),
        sa.ForeignKey(f"{table}.id", ondelete="CASCADE"),
        nullable=nullable,
    )


def upgrade() -> None:
    op.create_table(
        "sources",
        _id(),
        _reference("partition_id", "partitions"),
        _reference("knowledge_base_id", "knowledge_bases", nullable=True),
        _reference("owner_user_id", "users", nullable=True),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("identity", sa.String(2048), nullable=False),
        sa.UniqueConstraint("partition_id", "kind", "identity"),
    )
    op.create_index("ix_sources_partition_id", "sources", ["partition_id"])
    op.create_table(
        "source_versions",
        _id(),
        _reference("source_id", "sources"),
        _reference("partition_id", "partitions"),
        _reference("knowledge_base_id", "knowledge_bases", nullable=True),
        _reference("document_id", "documents", nullable=True),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("original_name", sa.String(255), nullable=False),
        sa.Column("mime_type", sa.String(100), nullable=False),
        sa.Column("label", sa.String(120), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("requested_url", sa.String(2048)),
        sa.Column("final_url", sa.String(2048)),
        sa.Column("published_at", sa.Date()),
        sa.Column("effective_at", sa.Date()),
        sa.Column("date_provenance", sa.JSON(), nullable=False),
        sa.Column("original_path", sa.String(500)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("coverage", sa.JSON(), nullable=False),
        sa.Column("active_build_id", sa.String(36)),
        sa.Column("active_generation_id", sa.String(36)),
        sa.UniqueConstraint("source_id", "sha256", "label"),
    )
    for column in ("partition_id", "knowledge_base_id", "document_id"):
        op.create_index(f"ix_source_versions_{column}", "source_versions", [column])
    op.create_table(
        "source_parse_builds",
        _id(),
        _reference("source_version_id", "source_versions"),
        sa.Column("parser_version", sa.String(40), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("coverage", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("source_version_id", "parser_version"),
    )
    op.create_table(
        "source_evidence_spans",
        _id(),
        _reference("source_version_id", "source_versions"),
        _reference("parse_build_id", "source_parse_builds"),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("section", sa.Text()),
        sa.Column("locator", sa.JSON(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.UniqueConstraint("parse_build_id", "ordinal"),
    )
    op.create_index(
        "ix_source_evidence_spans_version_build",
        "source_evidence_spans",
        ["source_version_id", "parse_build_id"],
    )
    op.create_table(
        "source_index_generations",
        _id(),
        _reference("source_version_id", "source_versions"),
        _reference("parse_build_id", "source_parse_builds"),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("span_count", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("embedding_model", sa.String(200), nullable=False),
        sa.Column("error_code", sa.String(50)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_source_index_generations_source_version_id",
        "source_index_generations",
        ["source_version_id"],
    )
    # The durable worker verifies the original bytes and freezes each readable file.
    # Same-name uploads start as independent logical sources.
    op.execute("""
        INSERT INTO sources (id, partition_id, knowledge_base_id, kind, identity)
        SELECT documents.id, documents.partition_id, documents.knowledge_base_id,
               'document', documents.id
        FROM documents
        JOIN knowledge_bases ON knowledge_bases.id = documents.knowledge_base_id
                            AND knowledge_bases.partition_id = documents.partition_id
        JOIN partitions ON partitions.id = documents.partition_id
        WHERE partitions.status = 'active' AND documents.status != 'deleting'
          AND (documents.error_code IS NULL OR documents.error_code != 'DELETE_CLEANUP_FAILED')
    """)
    op.execute("""
        INSERT INTO source_versions (
            id, source_id, partition_id, knowledge_base_id, document_id, kind,
            original_name, mime_type, label, sha256, acquired_at, date_provenance,
            status, coverage
        )
        SELECT documents.id, sources.id, sources.partition_id, sources.knowledge_base_id,
               documents.id, sources.kind, documents.original_name,
               documents.mime_type, documents.original_name, documents.sha256,
               documents.created_at, '{}', 'pending', '{}'
        FROM documents JOIN sources ON sources.id = documents.id
    """)


def downgrade() -> None:
    op.execute("DELETE FROM background_jobs WHERE job_type IN ('source_index', 'partition_delete')")
    for table in (
        "source_index_generations",
        "source_evidence_spans",
        "source_parse_builds",
        "source_versions",
        "sources",
    ):
        op.drop_table(table)
