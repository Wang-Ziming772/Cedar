"""RAGState TypedDict and Citation TypedDict — exact per spec §11.1.

All fields in RAGState use the add_messages reducer for the `messages` key.
"""

from __future__ import annotations

import operator
from typing import Annotated, Literal, TypedDict

from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages

from app.agent.named_documents import AvailableDocument, NamedDocumentResolution

# ── Citation TypedDict ──────────────────────────────────────────────

class Citation(TypedDict, total=False):
    """A single citation referencing a source in the evidence."""

    source_id: str  # e.g. "S1", "S2"
    source_type: Literal["document", "web"]
    title: str
    quote: str
    document_id: str | None
    chunk_id: str | None
    page: int | None
    url: str | None
    published_at: str | None  # ISO 8601
    accessed_at: str | None  # ISO 8601
    section: str | None
    evidence_id: str | None
    span_id: str | None
    anchors: list[dict]
    parse_build_id: str
    reading_coverage: dict
    source_version_id: str | None
    effective_at: str | None


# ── Evidence dict ───────────────────────────────────────────────────

class EvidenceDict(TypedDict, total=False):
    """A single evidence chunk."""

    content: str
    source_type: Literal["document", "web"]
    document_id: str | None
    chunk_id: str | None
    title: str
    page: int | None
    url: str | None
    published_at: str | None
    accessed_at: str | None
    score: float
    rrf_rank: int | None
    structure_rank: int
    structure_neighbor: bool
    rerank_rank: int | None
    source_id: str  # Assigned after context block building
    query_matches: list[str]
    snippet: str
    provider_score: float
    source_quality: Literal[
        "official", "first_party_platform", "reputable_third_party", "unknown"
    ]
    is_official: bool
    section: str | None
    chunk_index: int | None
    content_sha256: str | None
    evidence_id: str | None
    is_prior_snapshot: bool
    span_id: str
    anchors: list[dict]
    reading_coverage: dict
    source_version_id: str
    parse_build_id: str
    effective_at: str | None


class WebCandidate(TypedDict):
    candidate_id: str
    url: str
    title: str
    snippet: str
    query: str
    provider_date: str | None
    required_domains: list[str]


# ── RAGState ────────────────────────────────────────────────────────

class RAGState(TypedDict, total=False):
    """Complete state for the RAG agent graph — per spec §11.1."""

    # ── Conversation context ────────────────────────────────────────
    messages: Annotated[list[BaseMessage], add_messages]
    user_id: str
    partition_id: str
    conversation_id: str
    run_id: str

    # ── Retrieval configuration ─────────────────────────────────────
    knowledge_base_ids: list[str]
    selected_document_ids: list[str]
    retrieval_mode: Literal["documents", "fallback", "hybrid"]
    mode_profile: Literal["documents", "fallback", "hybrid"] | None
    mode_strategy: Literal["legacy", "legacy_fallback", "v2"]
    response_language: Literal["zh-CN", "en", "ja", "fr"]
    available_document_names: list[str]
    available_documents: list[AvailableDocument]
    named_document_resolution: NamedDocumentResolution
    named_document_status: Literal["none", "matched", "ambiguous"]
    target_document_ids: list[str]
    target_document_names: list[str]
    protected_aliases: list[str]
    source_lock: Literal["none", "named_document", "ambiguous"]
    allow_supplement: bool
    continuation_of_run_id: str | None
    supplement_request: dict[str, object] | None

    # Prior-turn context fast path. These values are loaded from the same
    # partition/conversation before the current user message is persisted.
    context_action: Literal["transform", "translate", "continue", "supplement"] | None
    context_source_answer: str
    context_source_citations: list[Citation]
    context_source_retrieval_mode: Literal["documents", "fallback", "hybrid"] | None
    context_supplement_request: dict[str, object] | None

    # ── Question processing ─────────────────────────────────────────
    original_question: str
    standalone_question: str
    intent: Literal["knowledge_query", "summary", "comparison", "chitchat"]
    requires_document_retrieval: bool
    retrieval_scope: Literal["none", "focused", "document_wide"]
    answer_detail: Literal["standard", "detailed", "exhaustive"]
    knowledge_policy: Literal["strict_sources", "model_primary"]
    task_type: Literal[
        "conversation", "source_lookup", "pedagogical_explanation", "analysis",
        "comparison", "summary",
    ]
    answer_sections: list[str]

    # ── Freshness flag ──────────────────────────────────────────────
    needs_fresh_information: bool
    web_search_required: bool

    # ── Query planning ──────────────────────────────────────────────
    document_queries: list[str]
    document_gaps: list[str]
    document_partial: bool
    web_queries: list[str]

    # Research-mode tool decisions and their checkpointed results.
    react_messages: list[BaseMessage]
    react_decisions: int
    react_actions: int
    react_web_actions: int
    react_observations: dict[str, dict[str, object]]
    react_stop_reason: str
    react_source_gaps: list[str]
    react_started_at: float
    react_web_pages: int
    react_required_hosts: list[str]
    react_web_candidates: dict[str, WebCandidate]
    react_opened_candidates: list[str]

    # ── Evidence collections ────────────────────────────────────────
    document_evidence: list[EvidenceDict]
    retrieval_reports: list[dict]
    graded_keys: list[str]
    adjacent_keys: list[str]
    prior_document_evidence: list[EvidenceDict]
    web_evidence: list[EvidenceDict]
    relevant_evidence: list[EvidenceDict]

    # ── Retrieval tracking ──────────────────────────────────────────
    document_retrieval_round: int
    web_search_round: int
    web_attempted: bool
    web_search_performed: bool
    web_search_failed: bool
    evidence_runtime_facts: dict[str, object]
    rewrite_count: int
    evidence_sufficient: bool

    # ── Answer generation ───────────────────────────────────────────
    draft_answer: str
    reviewed_answer: str
    fact_checks: list[dict]
    request_deadline: float
    citations: list[Citation]
    citation_valid: bool

    # ── Error handling ──────────────────────────────────────────────
    failure_reason: str | None
    answer_timeout: str
    retry_from_run_id: str

    # ── Trace ───────────────────────────────────────────────────────
    trace: Annotated[list[dict], operator.add]
