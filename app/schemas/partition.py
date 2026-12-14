"""Partition API schemas."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class PartitionCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    slug: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"^[a-zA-Z0-9\-_]+$",
    )
    description: str | None = Field(default=None, max_length=500)


class PartitionUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)


class PartitionResponse(BaseModel):
    id: str
    name: str
    slug: str
    description: str | None
    status: str
    role: str | None = None  # current user's role
    member_count: int = 0
    knowledge_base_count: int = 0
    document_count: int = 0
    updated_at: datetime
    created_at: datetime


class AddMemberRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    role: str = Field(pattern=r"^(editor|viewer)$")


class UpdateMemberRequest(BaseModel):
    role: str = Field(pattern=r"^(owner|editor|viewer)$")


class MemberResponse(BaseModel):
    user_id: str
    username: str
    display_name: str
    role: str
    last_seen_at: datetime | None = None
    is_current_user: bool = False
