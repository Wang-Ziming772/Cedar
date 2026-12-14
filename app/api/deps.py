"""FastAPI dependency injection — authentication and partition authorization."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC
from typing import NamedTuple

from fastapi import Cookie, Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.errors import (
    AuthRequiredError,
    CsrfInvalidError,
    ForbiddenError,
    PartitionNotFoundError,
)
from app.core.security import compute_token_digest, constant_time_compare
from app.db.models.auth_session import AuthSession
from app.db.models.partition import Partition
from app.db.models.partition_member import PartitionMember
from app.db.session import get_db


class CurrentUser(NamedTuple):
    id: str
    username: str
    display_name: str
    is_system_admin: bool


class PartitionScope(NamedTuple):
    user_id: str
    partition_id: str
    role: str  # "owner" | "editor" | "viewer"


# Simple in-memory rate limiter
@dataclass
class _RateLimitState:
    attempts: dict[str, list[float]] = field(default_factory=dict)

    def is_rate_limited(self, key: str) -> bool:
        now = time.time()
        window = settings.auth_login_window_minutes * 60
        if key not in self.attempts:
            return False
        self.attempts[key] = [t for t in self.attempts[key] if now - t < window]
        return len(self.attempts[key]) >= settings.auth_login_max_attempts

    def record_attempt(self, key: str) -> None:
        if key not in self.attempts:
            self.attempts[key] = []
        self.attempts[key].append(time.time())


_rate_limiter = _RateLimitState()


def get_login_rate_limit_key(username: str, request: Request) -> str:
    client_ip = request.client.host if request.client else "unknown"
    return f"{username.lower()}:{client_ip}"


def check_login_rate_limit(key: str) -> None:
    if _rate_limiter.is_rate_limited(key):
        from app.core.errors import ModelRateLimitedError

        raise ModelRateLimitedError("Too many login attempts. Please try again later.")


def record_login_attempt(key: str) -> None:
    _rate_limiter.record_attempt(key)


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
    folio_session: str | None = Cookie(default=None, alias=settings.auth_session_cookie_name),
) -> CurrentUser:
    """Validate session cookie and return current user.

    Raises AuthRequiredError if session is missing, expired, revoked, or user disabled.
    """
    if not folio_session:
        raise AuthRequiredError()

    token_digest = compute_token_digest(folio_session)
    result = await db.execute(
        select(AuthSession)
        .options(selectinload(AuthSession.user))
        .where(
            AuthSession.token_digest == token_digest,
            AuthSession.revoked_at.is_(None),
        )
    )
    session = result.scalar_one_or_none()

    if session is None:
        raise AuthRequiredError()

    if session.is_expired:
        raise AuthRequiredError()

    user = session.user
    if user.status != "active":
        raise AuthRequiredError()

    # Update last_seen
    from datetime import datetime

    session.last_seen_at = datetime.now(UTC)
    # Release SQLite's single-writer lock before slow endpoint work begins.
    await db.commit()

    return CurrentUser(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        is_system_admin=user.is_system_admin,
    )


async def get_partition_scope(
    partition_id: str,
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    required_role: str | None = None,
) -> PartitionScope:
    """Validate partition membership and return scope.

    Args:
        partition_id: From URL path parameter.
        current_user: Authenticated user.
        db: Database session.
        required_role: Minimum role for write operations. If None, any member role is accepted.

    Returns:
        PartitionScope with (user_id, partition_id, role).

    Raises:
        PartitionNotFoundError: If the partition doesn't exist or user is not a member.
        ForbiddenError: If the user's role doesn't meet required_role.
    """
    result = await db.execute(
        select(PartitionMember).join(Partition, Partition.id == PartitionMember.partition_id).where(
            Partition.status == "active",
            PartitionMember.partition_id == partition_id,
            PartitionMember.user_id == current_user.id,
        )
    )
    member = result.scalar_one_or_none()

    if member is None:
        raise PartitionNotFoundError()

    role_hierarchy = {"viewer": 0, "editor": 1, "owner": 2}

    if required_role and role_hierarchy.get(member.role, -1) < role_hierarchy.get(
        required_role, 999
    ):
        raise ForbiddenError()

    return PartitionScope(
        user_id=current_user.id,
        partition_id=member.partition_id,
        role=member.role,
    )


def require_editor(scope: PartitionScope = Depends(get_partition_scope)) -> PartitionScope:
    """Dependency that requires at least editor role."""
    if scope.role not in ("editor", "owner"):
        raise ForbiddenError()
    return scope


def require_owner(scope: PartitionScope = Depends(get_partition_scope)) -> PartitionScope:
    """Dependency that requires owner role."""
    if scope.role != "owner":
        raise ForbiddenError()
    return scope


async def validate_csrf(
    request: Request,
    x_csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    folio_csrf: str | None = Cookie(default=None, alias=settings.auth_csrf_cookie_name),
) -> None:
    """Validate CSRF for write methods (POST/PATCH/PUT/DELETE)."""
    validate_csrf_values(request.headers.get("Origin", ""), x_csrf_token, folio_csrf)


def validate_csrf_values(origin: str, header_token: str | None, cookie_token: str | None) -> None:
    """Validate CSRF values for both dependency and middleware callers."""
    # Validate Origin header
    if (
        settings.trusted_origins_list
        and origin not in settings.trusted_origins_list
        and (settings.app_env == "production" or origin)
    ):
        raise CsrfInvalidError()

    if not header_token or not cookie_token:
        raise CsrfInvalidError()

    if not constant_time_compare(header_token, cookie_token):
        raise CsrfInvalidError()
