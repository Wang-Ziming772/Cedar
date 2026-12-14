"""Knowledge base model (§8.5)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDMixin

if TYPE_CHECKING:
    from app.db.models.document import Document
    from app.db.models.partition import Partition


class KnowledgeBase(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "knowledge_bases"
    __table_args__ = (
        UniqueConstraint("partition_id", "name", name="uq_kb_partition_name"),
    )

    partition_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("partitions.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(
        String(100), nullable=False
    )
    description: Mapped[str | None] = mapped_column(
        String(500), nullable=True
    )
    embedding_model: Mapped[str] = mapped_column(
        String(200), nullable=False
    )
    embedding_dimension: Mapped[int] = mapped_column(
        Integer, nullable=False
    )
    created_by: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id"), nullable=False
    )

    # Relationships
    partition: Mapped[Partition] = relationship(
        "Partition", back_populates="knowledge_bases"
    )
    documents: Mapped[list[Document]] = relationship(
        "Document", back_populates="knowledge_base", cascade="all, delete-orphan"
    )
