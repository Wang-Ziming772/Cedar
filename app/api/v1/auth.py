"""Auth API endpoints (§13.3)."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    CurrentUser,
    check_login_rate_limit,
    get_current_user,
    get_login_rate_limit_key,
    record_login_attempt,
)
from app.core.config import settings
from app.core.errors import InvalidCredentialsError
from app.db.session import get_db
from app.schemas.auth import (
    CreateUserRequest,
    LoginRequest,
    LoginResponse,
    MeResponse,
    PartitionSummary,
    UserLookupResponse,
    UserResponse,
)
from app.services import auth as auth_service

router = APIRouter(tags=["auth"])


def _set_auth_cookies(
    response: Response,
    session_token: str,
    csrf_token: str,
    max_age: int,
    clear: bool = False,
) -> None:
    """Set or clear auth cookies."""
    if clear:
        session_val = ""
        csrf_val = ""
        max_age = 0
    else:
        session_val = session_token
        csrf_val = csrf_token

    response.set_cookie(
        key=settings.auth_session_cookie_name,
        value=session_val,
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite=settings.auth_cookie_samesite,
        path="/",
        max_age=max_age,
    )
    response.set_cookie(
        key=settings.auth_csrf_cookie_name,
        value=csrf_val,
        httponly=False,  # JS-readable for CSRF header
        secure=settings.auth_cookie_secure,
        samesite=settings.auth_cookie_samesite,
        path="/",
        max_age=max_age,
    )


@router.post("/auth/login", response_model=LoginResponse)
async def login(
    request: Request,
    body: LoginRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Authenticate user and set session + CSRF cookies."""
    rate_key = get_login_rate_limit_key(body.username, request)
    check_login_rate_limit(rate_key)

    try:
        user, session, session_token, csrf_token = await auth_service.authenticate_user(
            db, body.username, body.password,
        )
    except InvalidCredentialsError:
        record_login_attempt(rate_key)
        raise

    # A browser may use the returned cookie before request-scoped dependencies exit.
    await db.commit()
    max_age = settings.auth_session_ttl_hours * 3600
    _set_auth_cookies(response, session_token, csrf_token, max_age)

    return {
        "user": UserResponse(
            id=user.id,
            username=user.username,
            display_name=user.display_name,
            is_system_admin=user.is_system_admin,
            status=user.status,
            created_at=user.created_at,
            updated_at=user.updated_at,
        ),
        "expires_at": session.expires_at,
    }


@router.post("/auth/logout")
async def logout(
    request: Request,
    response: Response,
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    folio_session: str | None = __import__("fastapi").Cookie(
        default=None, alias=settings.auth_session_cookie_name
    ),
) -> dict:
    """Revoke session and clear cookies."""
    if folio_session:
        await auth_service.revoke_session(db, folio_session)
        await db.commit()
    _set_auth_cookies(response, "", "", 0, clear=True)
    return {"status": "ok"}


@router.get("/auth/me", response_model=MeResponse)
async def me(
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Return the current session, accessible partitions, and chat defaults."""
    partitions = await auth_service.get_user_partitions(db, current_user.id)

    return {
        "user": UserResponse(
            id=current_user.id,
            username=current_user.username,
            display_name=current_user.display_name,
            is_system_admin=current_user.is_system_admin,
            status="active",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        ),
        "partitions": [
            PartitionSummary(**p) for p in partitions
        ],
        "default_reasoning_effort": settings.deepseek_reasoning_effort,
        "web_search_enabled": settings.web_search_enabled,
    }


@router.get("/users", response_model=list[UserLookupResponse])
async def lookup_users(
    query: str = "",
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[UserLookupResponse]:
    """Search users. Available to system admins and partition owners."""
    if not current_user.is_system_admin:
        from sqlalchemy import select

        from app.core.errors import ForbiddenError
        from app.db.models.partition_member import PartitionMember

        owns_partition = await db.scalar(
            select(PartitionMember.user_id).where(
                PartitionMember.user_id == current_user.id,
                PartitionMember.role == "owner",
            ).limit(1)
        )
        if owns_partition is None:
            raise ForbiddenError()

    if not query or len(query) < 2:
        return []
    users = await auth_service.find_users(db, query)
    return [
        UserLookupResponse(
            id=u.id,
            username=u.username,
            display_name=u.display_name,
        )
        for u in users
    ]


@router.post("/users", response_model=UserResponse, status_code=201)
async def create_user(
    body: CreateUserRequest,
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserResponse:
    """Create a new local user. System admin only."""
    from app.core.errors import ForbiddenError
    if not current_user.is_system_admin:
        raise ForbiddenError()

    user = await auth_service.create_user(
        db, body.username, body.display_name, body.password, body.is_system_admin,
    )
    return UserResponse(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        is_system_admin=user.is_system_admin,
        status=user.status,
        created_at=user.created_at,
        updated_at=user.updated_at,
    )
