"""User model (§8.1)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import Boolean, Enum, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDMixin

if TYPE_CHECKING:
    from app.db.models.auth_session import AuthSession
    from app.db.models.partition_member import PartitionMember


class User(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "users"

    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    display_name: Mapped[str] = mapped_column(String(100), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(
        Enum("active", "disabled", name="user_status"), default="active", nullable=False
    )
    is_system_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # Relationships
    auth_sessions: Mapped[list[AuthSession]] = relationship(
        "AuthSession", back_populates="user", cascade="all, delete-orphan"
    )
    partition_memberships: Mapped[list[PartitionMember]] = relationship(
        "PartitionMember", back_populates="user", cascade="all, delete-orphan"
    )
