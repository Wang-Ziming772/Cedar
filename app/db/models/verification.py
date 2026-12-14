"""SQLite records for durable verification and immutable report revisions."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDMixin, utcnow


class VerificationRun(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "verification_runs"
    __table_args__ = (
        UniqueConstraint(
            "partition_id",
            "created_by",
            "operation",
            "client_request_id",
            name="uq_verification_request",
        ),
        Index("ix_verification_dispatch", "status", "lease_expires_at", "created_at"),
    )

    partition_id: Mapped[str] = mapped_column(ForeignKey("partitions.id", ondelete="CASCADE"))
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    operation: Mapped[str] = mapped_column(String(16))
    client_request_id: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[str] = mapped_column(String(64))
    inputs: Mapped[dict] = mapped_column(JSON)
    executor_version: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="queued")
    progress: Mapped[dict] = mapped_column(JSON)
    budget: Mapped[dict] = mapped_column(JSON)
    quality: Mapped[str | None] = mapped_column(String(16))
    stop_reason: Mapped[str | None] = mapped_column(String(100))
    error_code: Mapped[str | None] = mapped_column(String(100))
    artifact_id: Mapped[str | None] = mapped_column(String(36))
    artifact_revision: Mapped[int | None]
    event_sequence: Mapped[int] = mapped_column(default=0)
    lease_generation: Mapped[int] = mapped_column(default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accounted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class VerificationEvent(Base):
    __tablename__ = "verification_events"

    run_id: Mapped[str] = mapped_column(
        ForeignKey("verification_runs.id", ondelete="CASCADE"), primary_key=True
    )
    sequence: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class VerificationStep(Base):
    __tablename__ = "verification_steps"

    run_id: Mapped[str] = mapped_column(
        ForeignKey("verification_runs.id", ondelete="CASCADE"), primary_key=True
    )
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    generation: Mapped[int]
    outbound: Mapped[str | None] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16))
    reservations: Mapped[dict] = mapped_column(JSON)
    attempts: Mapped[int] = mapped_column(Integer, default=1)
    result: Mapped[dict | list | str | int | float | bool | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class VerificationArtifact(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "verification_artifacts"
    __table_args__ = (Index("ix_verification_artifact_owner", "partition_id", "created_by"),)

    partition_id: Mapped[str] = mapped_column(ForeignKey("partitions.id", ondelete="CASCADE"))
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    current_revision: Mapped[int]
    last_revision: Mapped[int]


class ArtifactRevision(Base):
    __tablename__ = "verification_artifact_revisions"

    artifact_id: Mapped[str] = mapped_column(
        ForeignKey("verification_artifacts.id", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(primary_key=True)
    parent_revision: Mapped[int | None]
    run_id: Mapped[str] = mapped_column(ForeignKey("verification_runs.id", ondelete="CASCADE"))
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    report: Mapped[dict] = mapped_column(JSON)
    quality: Mapped[str] = mapped_column(String(16))
    source_version_ids: Mapped[list[str]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
