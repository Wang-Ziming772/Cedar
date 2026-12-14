"""Regression tests for datetimes returned by SQLite without timezone data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

from app.db.base import ensure_utc
from app.db.models.auth_session import AuthSession


def _session(expires_at: datetime) -> AuthSession:
    return AuthSession(
        user_id="user-1",
        token_digest="digest",
        expires_at=expires_at,
    )


def test_ensure_utc_attaches_utc_to_naive_datetime() -> None:
    value = datetime(2026, 1, 2, 3, 4, 5)

    assert ensure_utc(value) == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def test_ensure_utc_converts_aware_datetime() -> None:
    value = datetime(2026, 1, 2, 11, 4, 5, tzinfo=timezone(timedelta(hours=8)))

    assert ensure_utc(value) == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def test_auth_session_expiration_accepts_naive_sqlite_datetime() -> None:
    now = datetime.now(UTC)

    assert _session((now - timedelta(minutes=1)).replace(tzinfo=None)).is_expired
    assert not _session((now + timedelta(minutes=1)).replace(tzinfo=None)).is_expired
