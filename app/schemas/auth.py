"""Auth API schemas."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from app.core.model_types import DeepSeekReasoningEffort


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1)


class LoginResponse(BaseModel):
    user: UserResponse
    expires_at: datetime


class UserResponse(BaseModel):
    id: str
    username: str
    display_name: str
    is_system_admin: bool
    status: str
    created_at: datetime
    updated_at: datetime


class CreateUserRequest(BaseModel):
    username: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"^[a-zA-Z0-9._-]+$",
    )
    display_name: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1)
    is_system_admin: bool = False

    @field_validator("password")
    @classmethod
    def validate_password_length(cls, value: str) -> str:
        from app.core.config import settings

        if len(value) < settings.auth_password_min_length:
            raise ValueError(
                f"Password must be at least {settings.auth_password_min_length} characters."
            )
        return value


class UserLookupResponse(BaseModel):
    id: str
    username: str
    display_name: str


class PartitionSummary(BaseModel):
    id: str
    name: str
    slug: str
    role: str
    member_count: int


class MeResponse(BaseModel):
    user: UserResponse
    partitions: list[PartitionSummary]
    default_reasoning_effort: DeepSeekReasoningEffort
    web_search_enabled: bool = True
