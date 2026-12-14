"""Version selector, original preview, and evidence responses."""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.db.base import ensure_utc


class SourceVersionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    source_id: str
    document_id: str | None
    knowledge_base_id: str | None
    kind: str
    original_name: str
    mime_type: str
    label: str
    sha256: str
    status: str
    coverage: dict
    active_build_id: str | None
    active_generation_id: str | None
    read_on_demand: bool = False
    acquired_at: datetime
    requested_url: str | None
    final_url: str | None
    published_at: date | None
    effective_at: date | None
    date_provenance: dict

    @field_validator("acquired_at")
    @classmethod
    def preserve_utc(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class EvidenceSpanResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    source_version_id: str
    parse_build_id: str
    ordinal: int
    section: str | None
    locator: dict
    text: str
    sha256: str


class EvidenceResponse(EvidenceSpanResponse):
    source: SourceVersionResponse


class SourcePreviewResponse(BaseModel):
    source: SourceVersionResponse
    parse_build_id: str | None
    spans: list[EvidenceSpanResponse]
    original_url: str | None
    next_offset: int | None
    coverage: dict


class PublicPaperRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    url: str = Field(min_length=1, max_length=2048)


class AttachSourceVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str = Field(min_length=1, max_length=36)
    label: str = Field(min_length=1, max_length=120)
    published_at: date | None = None
    effective_at: date | None = None
    date_provenance: str | None = Field(default=None, max_length=500)
