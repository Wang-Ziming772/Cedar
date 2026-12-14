"""Knowledge base API schemas."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class CreateKnowledgeBaseRequest(BaseModel):
    """Request to create a new knowledge base."""

    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)

    model_config = {"extra": "forbid"}


class UpdateKnowledgeBaseRequest(BaseModel):
    """Request to update an existing knowledge base."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)

    model_config = {"extra": "forbid"}


class KnowledgeBaseResponse(BaseModel):
    """Knowledge base details returned to the client."""

    id: str
    name: str
    description: str | None
    embedding_model: str
    embedding_dimension: int
    document_count: int = 0
    ready_document_count: int = 0
    chunk_count: int = 0
    created_by: str
    updated_at: datetime
    created_at: datetime
