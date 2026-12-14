"""Document model (§8.6)."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, Enum, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDMixin

if TYPE_CHECKING:
    from app.db.models.knowledge_base import KnowledgeBase


class Document(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint(
            "partition_id", "knowledge_base_id", "sha256",
            name="uq_document_partition_kb_sha256",
        ),
    )

    partition_id: Mapped[str] = mapped_column(
        String(36), nullable=False, index=True
    )
    knowledge_base_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
        nullable=False,
    )
    uploaded_by: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id"), nullable=False
    )
    original_name: Mapped[str] = mapped_column(
        String(255), nullable=False
    )
    stored_path: Mapped[str] = mapped_column(
        String(500), nullable=False
    )
    mime_type: Mapped[str] = mapped_column(
        String(100), nullable=False
    )
    size_bytes: Mapped[int] = mapped_column(
        Integer, nullable=False
    )
    sha256: Mapped[str] = mapped_column(
        String(64), nullable=False
    )
    status: Mapped[str] = mapped_column(
        Enum("pending", "indexing", "ready", "failed", "deleting", name="document_status"),
        default="pending",
        nullable=False,
    )
    error_code: Mapped[str | None] = mapped_column(
        String(50), nullable=True
    )
    error_message: Mapped[str | None] = mapped_column(
        String(500), nullable=True
    )
    page_count: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )
    chunk_count: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False
    )
    indexed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Relationships
    knowledge_base: Mapped[KnowledgeBase] = relationship(
        "KnowledgeBase", back_populates="documents"
    )
