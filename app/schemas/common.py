"""Common API schemas."""

from __future__ import annotations

from typing import Generic, TypeVar

from pydantic import BaseModel

T = TypeVar("T")


class CursorPage(BaseModel, Generic[T]):
    """Cursor-based pagination response."""

    items: list[T]
    total: int
    next_cursor: str | None = None


class ErrorResponse(BaseModel):
    """Standard error response body."""

    code: str
    message: str
    request_id: str
    details: dict = {}
