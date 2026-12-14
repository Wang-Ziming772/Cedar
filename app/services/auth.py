"""Authentication service."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import InvalidCredentialsError
from app.core.security import (
    compute_token_digest,
    generate_csrf_token,
    generate_token,
    hash_password,
    verify_password,
)
from app.db.models.auth_session import AuthSession
from app.db.models.partition_member import PartitionMember
from app.db.models.user import User

_DUMMY_PASSWORD_HASH = hash_password("folio-dummy-password-verification-value")


async def authenticate_user(
    db: AsyncSession,
    username: str,
    password: str,
) -> tuple[User, AuthSession, str, str]:
    """Verify credentials and create a new session.

    Returns (user, session, session_token, csrf_token).
    """
    username_clean = username.strip().lower()
    if not re.match(r"^[a-zA-Z0-9._-]+$", username_clean):
        raise InvalidCredentialsError()

    result = await db.execute(
        select(User).where(User.username == username_clean)
    )
    user = result.scalar_one_or_none()

    if user is None:
        verify_password(password, _DUMMY_PASSWORD_HASH)
        raise InvalidCredentialsError()

    valid, new_hash = verify_password(password, user.password_hash)
    if not valid or user.status != "active":
        raise InvalidCredentialsError()

    if new_hash:
        user.password_hash = new_hash

    # Create session
    session_token = generate_token(32)
    token_digest = compute_token_digest(session_token)
    now = datetime.now(UTC)
    expires_at = now + timedelta(seconds=AuthSession.default_ttl())

    session = AuthSession(
        user_id=user.id,
        token_digest=token_digest,
        expires_at=expires_at,
        last_seen_at=now,
    )
    db.add(session)
    await db.flush()

    csrf_token = generate_csrf_token()

    return user, session, session_token, csrf_token


async def revoke_session(
    db: AsyncSession,
    session_token: str,
) -> None:
    """Revoke an auth session."""
    token_digest = compute_token_digest(session_token)
    now = datetime.now(UTC)

    await db.execute(
        update(AuthSession)
        .where(
            AuthSession.token_digest == token_digest,
            AuthSession.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )


async def get_user_partitions(
    db: AsyncSession,
    user_id: str,
) -> list[dict]:
    """Get partition summaries for a user."""
    from sqlalchemy.orm import selectinload

    result = await db.execute(
        select(PartitionMember)
        .options(selectinload(PartitionMember.partition))
        .where(PartitionMember.user_id == user_id)
    )
    memberships = result.scalars().all()

    summaries = []
    for m in memberships:
        p = m.partition
        if p.status != "active":
            continue
        # Count members
        count_result = await db.execute(
            select(PartitionMember).where(
                PartitionMember.partition_id == p.id
            )
        )
        member_count = len(count_result.scalars().all())

        summaries.append({
            "id": p.id,
            "name": p.name,
            "slug": p.slug,
            "role": m.role,
            "member_count": member_count,
        })

    return summaries


async def create_user(
    db: AsyncSession,
    username: str,
    display_name: str,
    password: str,
    is_system_admin: bool = False,
) -> User:
    """Create a new local user."""
    username_clean = username.strip().lower()

    # Check uniqueness
    result = await db.execute(
        select(User).where(User.username == username_clean)
    )
    if result.scalar_one_or_none():
        from app.core.errors import InvalidRequestError
        raise InvalidRequestError("Username already exists.")

    user = User(
        username=username_clean,
        display_name=display_name.strip(),
        password_hash=hash_password(password),
        is_system_admin=is_system_admin,
    )
    db.add(user)
    await db.flush()
    return user


async def find_users(
    db: AsyncSession,
    query: str,
) -> list[User]:
    """Search users by username or display_name."""
    result = await db.execute(
        select(User).where(
            User.username.ilike(f"%{query}%")
            | User.display_name.ilike(f"%{query}%")
        )
    )
    return list(result.scalars().all())
