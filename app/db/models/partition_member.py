"""Partition member model (§8.4)."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, Enum, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, utcnow

if TYPE_CHECKING:
    from app.db.models.partition import Partition
    from app.db.models.user import User


class PartitionMember(Base):
    __tablename__ = "partition_members"
    __table_args__ = (
        UniqueConstraint("partition_id", "user_id", name="uq_partition_member"),
    )

    partition_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("partitions.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(
        Enum("owner", "editor", "viewer", name="member_role"),
        default="viewer",
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    # Relationships
    partition: Mapped[Partition] = relationship(
        "Partition", back_populates="members"
    )
    user: Mapped[User] = relationship(
        "User", back_populates="partition_memberships"
    )
