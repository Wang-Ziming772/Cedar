"""Agent run model (§8.9)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, Enum, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UUIDMixin, utcnow


class AgentRun(Base, UUIDMixin):
    __tablename__ = "agent_runs"
    __table_args__ = (
        UniqueConstraint(
            "partition_id",
            "requested_by",
            "client_request_id",
            name="uq_run_idempotent",
        ),
    )

    partition_id: Mapped[str] = mapped_column(
        String(36), nullable=False, index=True
    )
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    requested_by: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id"), nullable=False, index=True
    )
    client_request_id: Mapped[str] = mapped_column(
        String(36), nullable=False
    )
    user_message_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("messages.id"), nullable=False
    )
    assistant_message_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("messages.id"), nullable=True
    )
    knowledge_base_ids_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    retrieval_mode: Mapped[str] = mapped_column(
        Enum("documents", "fallback", "hybrid", name="run_retrieval_mode"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        Enum("queued", "running", "completed", "failed", "cancelled", name="run_status"),
        default="queued",
        nullable=False,
    )
    trace_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
