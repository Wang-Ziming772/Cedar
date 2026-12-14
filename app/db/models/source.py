"""Frozen sources, parser builds, evidence locations and search generations."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    JSON,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UUIDMixin, utcnow


class Source(Base, UUIDMixin):
    __tablename__ = "sources"
    __table_args__ = (UniqueConstraint("partition_id", "kind", "identity"),)

    partition_id: Mapped[str] = mapped_column(
        ForeignKey("partitions.id", ondelete="CASCADE"), index=True
    )
    knowledge_base_id: Mapped[str | None] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="CASCADE")
    )
    owner_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(12))
    identity: Mapped[str] = mapped_column(String(2048))


class SourceVersion(Base, UUIDMixin):
    __tablename__ = "source_versions"
    __table_args__ = (UniqueConstraint("source_id", "sha256", "label"),)

    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"))
    partition_id: Mapped[str] = mapped_column(
        ForeignKey("partitions.id", ondelete="CASCADE"), index=True
    )
    knowledge_base_id: Mapped[str | None] = mapped_column(
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    document_id: Mapped[str | None] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(12))
    original_name: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(100))
    label: Mapped[str] = mapped_column(String(120))
    sha256: Mapped[str] = mapped_column(String(64))
    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    requested_url: Mapped[str | None] = mapped_column(String(2048))
    final_url: Mapped[str | None] = mapped_column(String(2048))
    published_at: Mapped[date | None] = mapped_column(Date)
    effective_at: Mapped[date | None] = mapped_column(Date)
    date_provenance: Mapped[dict] = mapped_column(JSON, default=dict)
    original_path: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(16), default="pending")
    coverage: Mapped[dict] = mapped_column(JSON, default=dict)
    active_build_id: Mapped[str | None] = mapped_column(String(36))
    active_generation_id: Mapped[str | None] = mapped_column(String(36))


class ParseBuild(Base, UUIDMixin):
    __tablename__ = "source_parse_builds"
    __table_args__ = (UniqueConstraint("source_version_id", "parser_version"),)

    source_version_id: Mapped[str] = mapped_column(
        ForeignKey("source_versions.id", ondelete="CASCADE")
    )
    parser_version: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(16))
    coverage: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class EvidenceSpan(Base, UUIDMixin):
    __tablename__ = "source_evidence_spans"
    __table_args__ = (
        UniqueConstraint("parse_build_id", "ordinal"),
        Index("ix_source_evidence_spans_version_build", "source_version_id", "parse_build_id"),
    )

    source_version_id: Mapped[str] = mapped_column(
        ForeignKey("source_versions.id", ondelete="CASCADE")
    )
    parse_build_id: Mapped[str] = mapped_column(
        ForeignKey("source_parse_builds.id", ondelete="CASCADE")
    )
    ordinal: Mapped[int] = mapped_column(Integer)
    section: Mapped[str | None] = mapped_column(Text)
    locator: Mapped[dict] = mapped_column(JSON)
    text: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64))


class SourceIndexGeneration(Base, UUIDMixin):
    __tablename__ = "source_index_generations"

    source_version_id: Mapped[str] = mapped_column(
        ForeignKey("source_versions.id", ondelete="CASCADE"), index=True
    )
    parse_build_id: Mapped[str] = mapped_column(
        ForeignKey("source_parse_builds.id", ondelete="CASCADE")
    )
    status: Mapped[str] = mapped_column(String(20))
    span_count: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    embedding_model: Mapped[str] = mapped_column(String(200))
    embedding_profile: Mapped[str | None] = mapped_column(String(20))
    error_code: Mapped[str | None] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
