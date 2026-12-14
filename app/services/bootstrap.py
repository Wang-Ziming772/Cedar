"""Idempotent first-run initialization for a self-hosted instance."""

from __future__ import annotations

from sqlalchemy import select

from app.core.config import settings
from app.core.security import hash_password
from app.db.models.user import User
from app.db.session import async_session


async def ensure_initial_admin() -> bool:
    """Create the configured administrator once; return whether one was created."""
    username = settings.initial_admin_username.strip().lower()
    password = settings.initial_admin_password.get_secret_value()
    if not username or not password:
        return False

    async with async_session() as db:
        existing = await db.execute(select(User.id).where(User.username == username))
        if existing.scalar_one_or_none() is not None:
            return False
        db.add(User(
            username=username,
            display_name=username,
            password_hash=hash_password(password),
            is_system_admin=True,
            status="active",
        ))
        await db.commit()
        return True
