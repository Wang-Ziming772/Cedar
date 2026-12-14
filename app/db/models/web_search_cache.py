"""WebSearchCache model — partition-scoped cache for web search results."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UUIDMixin, utcnow


class WebSearchCache(Base, UUIDMixin):
    __tablename__ = "web_search_cache"
    __table_args__ = (
        UniqueConstraint(
            "partition_id", "provider", "query_hash",
            name="uq_ws_cache_partition_provider_hash",
        ),
    )

    partition_id: Mapped[str] = mapped_column(
        String(36), nullable=False, index=True
    )
    query_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="SHA-256 of provider + normalized query"
    )
    provider: Mapped[str] = mapped_column(
        String(50), nullable=False, comment="e.g. 'tavily'"
    )
    results_json: Mapped[dict] = mapped_column(
        JSON, nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
