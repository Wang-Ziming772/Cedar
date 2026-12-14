"""Chat and conversation API schemas (§13.9-13.10)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.core.model_types import DeepSeekReasoningEffort

# ── Conversation ─────────────────────────────────────────────────

class CreateConversationRequest(BaseModel, extra="forbid"):
    title: str | None = Field(default=None, max_length=120)
    knowledge_base_ids: list[str] = Field(default_factory=list, max_length=20)
    retrieval_mode: str = Field(default="fallback", pattern=r"^(documents|fallback|hybrid)$")

    @model_validator(mode="after")
    def require_scope_outside_research(self) -> CreateConversationRequest:
        if not self.knowledge_base_ids and self.retrieval_mode != "hybrid":
            raise ValueError("At least one knowledge base is required outside research mode.")
        return self


class UpdateConversationRequest(BaseModel, extra="forbid"):
    title: str | None = Field(default=None, max_length=120)
    retrieval_mode: str | None = Field(default=None, pattern=r"^(documents|fallback|hybrid)$")
    knowledge_base_ids: list[str] | None = Field(default=None, max_length=20)


class ConversationResponse(BaseModel):
    id: str
    title: str
    retrieval_mode: str
    knowledge_base_ids: list[str]
    knowledge_base_names: list[str]
    last_message_preview: str | None = None
    message_count: int = 0
    created_at: datetime
    updated_at: datetime


# ── Messages ─────────────────────────────────────────────────────

class SendMessageRequest(BaseModel, extra="forbid"):
    document_ids: list[str] | None = Field(default=None, min_length=1, max_length=8)
    client_request_id: str = Field(min_length=36, max_length=36)
    content: str = Field(min_length=1, max_length=8000)
    knowledge_base_ids: list[str] | None = Field(default=None, max_length=20)
    retrieval_mode: str | None = Field(default=None, pattern=r"^(documents|fallback|hybrid)$")
    response_language: Literal["zh-CN", "en", "ja", "fr"] = "zh-CN"
    reasoning_effort: DeepSeekReasoningEffort | None = None
    allow_supplement: bool = False
    continuation_of_run_id: str | None = Field(default=None, min_length=1, max_length=64)
    retry_from_run_id: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def single_action(self) -> SendMessageRequest:
        if self.retry_from_run_id and (self.continuation_of_run_id or self.allow_supplement):
            raise ValueError("不能在复用证据时追加其他来源。")
        return self


class CitationResponse(BaseModel):
    source_id: str
    source_type: Literal["document", "web"]
    title: str
    document_id: str | None = None
    page: int | None = None
    chunk_id: str | None = None
    section: str | None = None
    evidence_id: str | None = None
    span_id: str | None = None
    parse_build_id: str | None = None
    anchors: list[dict] = Field(default_factory=list)
    reading_coverage: dict | None = None
    source_version_id: str | None = None
    effective_at: date | None = None
    url: str | None = None
    published_at: datetime | None = None
    accessed_at: datetime | None = None
    quote: str


class MessageResponse(BaseModel):
    document_ids: list[str] = Field(default_factory=list)
    id: str
    role: Literal["user", "assistant"]
    content: str
    reasoning_content: str | None = None
    citations: list[CitationResponse] | None = None
    run_id: str | None = None
    supplement: dict | None = None
    evidence_path: dict | None = None
    fact_checks: list[dict] = Field(default_factory=list)
    created_at: datetime


class NonStreamingResponse(BaseModel):
    run_id: str
    message_id: str
    partition_id: str
    conversation_id: str
    content: str
    reasoning_content: str | None = None
    citations: list[CitationResponse]
    fact_checks: list[dict] = Field(default_factory=list)
    evidence_path: dict | None = None
    trace: dict
    created_at: datetime


# ── Agent Runs ───────────────────────────────────────────────────

class RunResponse(BaseModel):
    can_retry_evidence: bool = False
    id: str
    status: str
    conversation_id: str
    user_message_id: str
    assistant_message_id: str | None = None
    knowledge_base_ids: list[str]
    retrieval_mode: str
    trace: dict | None = None
    error_code: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


# ── Dashboard ────────────────────────────────────────────────────

class DashboardResponse(BaseModel):
    knowledge_base_count: int = 0
    document_count: int = 0
    ready_document_count: int = 0
    chunk_count: int = 0
    month_question_count: int = 0
    storage_bytes: int = 0
    member_count: int = 0


class SearchResultItem(BaseModel):
    type: str  # document, knowledge_base, conversation
    id: str
    title: str
    subtitle: str | None = None
    updated_at: datetime


# ── Web Search ───────────────────────────────────────────────────

class WebSearchStatsResponse(BaseModel):
    today_search_count: int = 0
    source_count: int = 0
    cache_hit_rate: float = 0.0
    status: str = "ok"


class WebHistoryItem(BaseModel):
    id: str
    title: str
    url: str
    domain: str
    trigger_mode: str
    citation_count: int = 0
    accessed_at: datetime
    status: str


class ManualSearchRequest(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=500)
    max_results: int = Field(default=5, ge=1, le=10)
