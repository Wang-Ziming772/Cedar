"""Conversation model (§8.7)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import Boolean, Enum, ForeignKey, String, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDMixin

if TYPE_CHECKING:
    from app.db.models.message import Message


class Conversation(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "conversations"

    partition_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("partitions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_by: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    title_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    retrieval_mode: Mapped[str] = mapped_column(
        Enum("documents", "fallback", "hybrid", name="retrieval_mode"),
        default="fallback",
        nullable=False,
    )

    # Relationships
    knowledge_base_links: Mapped[list[ConversationKnowledgeBase]] = relationship(
        "ConversationKnowledgeBase", back_populates="conversation", cascade="all, delete-orphan"
    )
    messages: Mapped[list[Message]] = relationship(
        "Message", back_populates="conversation", cascade="all, delete-orphan"
    )


class ConversationKnowledgeBase(Base):
    __tablename__ = "conversation_knowledge_bases"
    __table_args__ = (
        UniqueConstraint("conversation_id", "knowledge_base_id", name="uq_conv_kb"),
    )

    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
    )
    knowledge_base_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), primary_key=True
    )

    # Relationships
    conversation: Mapped[Conversation] = relationship(
        "Conversation", back_populates="knowledge_base_links"
    )
