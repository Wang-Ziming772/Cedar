"""Document API schemas."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel


class DocumentResponse(BaseModel):
    """Document details returned in list/get responses."""

    id: str
    original_name: str
    knowledge_base_id: str
    knowledge_base_name: str | None = None
    size_bytes: int
    status: str
    error_code: str | None = None
    chunk_count: int
    indexed_at: datetime | None = None
    updated_at: datetime
    created_at: datetime


class ContentResponse(BaseModel):
    """A single chunk's text content."""

    content: str
    page: int | None = None
    chunk_id: str | None = None
    span_id: str | None = None
    source_version_id: str | None = None
    source_name: str


class DocumentUploadResponse(BaseModel):
    """Response returned immediately after initiating a document upload."""

    id: str
    original_name: str
    status: str
    size_bytes: int
    sha256: str
    created_at: datetime
