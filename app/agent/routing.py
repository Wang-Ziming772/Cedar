"""Conditional edge routing functions for the RAG agent graph.

Each function receives the current RAGState and returns the name of the
next node to execute. For hybrid mode fan-out, route_after_plan returns
a list of node names (LangGraph interprets lists as parallel Send targets).

Loop limits are enforced before allowing another retrieval or rewrite round.
"""

from __future__ import annotations

from app.agent.mode_strategy import active_mode_profile
from app.agent.source_intent import local_sources_only, public_sources_requested
from app.agent.state import RAGState
from app.core.config import settings

# ── Route after prepare_question ────────────────────────────────────────

def _explicit_source_route(state: RAGState) -> str | None:
    """Respect an explicit local boundary and never retrieve from an empty scope."""
    question = state.get("original_question") or state.get("standalone_question", "")
    if local_sources_only(question):
        return (
            "insufficient_response"
            if state.get("knowledge_base_ids") == []
            else "plan_document_queries"
        )
    if (
        state.get("retrieval_mode") == "hybrid"
        and state.get("knowledge_base_ids") == []
        and state.get("intent") != "chitchat"
    ):
        return "plan_web_queries"
    if state.get("web_search_required") and public_sources_requested(question):
        return "plan_web_queries"
    return None


def route_after_prepare(state: RAGState) -> str:
    """Route non-document questions directly; otherwise begin document retrieval."""
    profile = active_mode_profile(state.get("retrieval_mode", "fallback"))
    if profile is None:
        return _legacy_route_after_prepare(state)
    if state.get("failure_reason"):
        return "insufficient_response"
    if state.get("source_lock") == "ambiguous":
        return "insufficient_response"
    if state.get("context_action"):
        return "context_response"
    if route := _explicit_source_route(state):
        return route
    intent = state.get("intent", "knowledge_query")
    if intent == "chitchat":
        return "direct_response"
    if not state.get("requires_document_retrieval", True):
        if state.get("web_search_required", False):
            return "plan_web_queries"
        if (
            state.get("needs_fresh_information", False)
            and profile.web_for_freshness
        ):
            return "plan_web_queries"
        return "direct_response"
    return "plan_document_queries"


def _legacy_route_after_prepare(state: RAGState) -> str:
    """Stage A preparation route retained for immediate recovery."""
    if state.get("failure_reason"):
        return "insufficient_response"
    if state.get("source_lock") == "ambiguous":
        return "insufficient_response"
    if state.get("context_action"):
        return "context_response"
    if route := _explicit_source_route(state):
        return route
    intent = state.get("intent", "knowledge_query")
    if intent == "chitchat":
        return "direct_response"
    if not state.get("requires_document_retrieval", True):
        if state.get("web_search_required", False):
            return "plan_web_queries"
        if (
            state.get("needs_fresh_information", False)
            and state.get("retrieval_mode", "fallback") in {"fallback", "hybrid"}
        ):
            return "plan_web_queries"
        return "direct_response"
    return "plan_document_queries"


# ── Route after plan_document_queries ───────────────────────────────────

def route_after_plan(state: RAGState) -> str:
    """Route from plan_document_queries.

    hybrid mode → parallel fan-out to BOTH retrieve_documents AND plan_web_queries.
    documents/fallback → retrieve_documents (single path).
    """
    if state.get("failure_reason"):
        return "insufficient_response"
    return "retrieve_documents"


# ── Route after retrieve_documents ──────────────────────────────────────

def route_after_retrieve(state: RAGState) -> str:
    """hybrid mode → grade_and_merge_evidence (converge with web path).
    All other modes → grade_document_evidence.
    """
    profile = active_mode_profile(state.get("retrieval_mode", "fallback"))
    if profile is None:
        return _legacy_route_after_retrieve(state)
    if state.get("failure_reason"):
        return "insufficient_response"
    if local_sources_only(state.get("original_question", "")):
        return "grade_document_evidence"
    if profile.web_after_document_retrieval:
        return "plan_web_queries"
    return "grade_document_evidence"


def _legacy_route_after_retrieve(state: RAGState) -> str:
    """Stage A post-document route retained for immediate recovery."""
    if state.get("failure_reason"):
        return "insufficient_response"
    if local_sources_only(state.get("original_question", "")):
        return "grade_document_evidence"
    mode = state.get("retrieval_mode", "fallback")
    if mode == "hybrid":
        return "plan_web_queries"
    return "grade_document_evidence"


# ── Route after grade_document_evidence ─────────────────────────────────

def _last_document_step(state: RAGState) -> str:
    """A partly evidenced answer must stay inside the document boundary."""
    if (
        state.get("document_partial")
        and state.get("retrieval_mode") == "documents"
        and state.get("knowledge_policy") == "strict_sources"
        and not state.get("needs_fresh_information")
        and state.get("relevant_evidence")
        and all(
            item.get("source_type") == "document"
            and item.get("document_id") in state.get("target_document_ids", [])
            for item in state["relevant_evidence"]
        )
    ):
        return "generate_answer"
    return "insufficient_response"


def route_after_grade(state: RAGState) -> str:
    """Route from grade_document_evidence based on mode, sufficiency, and limits.

    documents mode:
      - sufficient → generate_answer
      - can retry (round < max AND rewrite < max) → rewrite_document_queries
      - else → insufficient_response

    fallback mode:
      - sufficient AND fresh covered → generate_answer
      - can retry → rewrite_document_queries
      - else → decide_web_search

    hybrid mode:
      - always → grade_and_merge_evidence (converge with web search results)
    """
    profile = active_mode_profile(state.get("retrieval_mode", "fallback"))
    if profile is None:
        return _legacy_route_after_grade(state)
    if state.get("failure_reason"):
        return "insufficient_response"
    sufficient = state.get("evidence_sufficient", False)
    rewrite_count = state.get("rewrite_count", 0)
    retrieval_round = state.get("document_retrieval_round", 0)
    needs_fresh = state.get("needs_fresh_information", False)
    if state.get("knowledge_policy") == "model_primary" and not needs_fresh:
        return "generate_answer"
    if (
        profile.mode == "fallback"
        and state.get("allow_supplement", False)
        and not needs_fresh
    ):
        return "generate_answer"

    if profile.web_after_document_retrieval:
        return "grade_and_merge_evidence"

    can_retry = (
        retrieval_round < settings.max_retrieval_rounds
        and rewrite_count < settings.max_rewrites
    )

    # Document-related requests are an evidence boundary in smart mode. Ask
    # before crossing it; research mode remains proactive through its merge path.
    if (
        profile.mode == "fallback"
        and state.get("knowledge_policy") == "strict_sources"
        and not state.get("allow_supplement", False)
        and not needs_fresh
        and not state.get("web_search_required", False)
    ):
        if sufficient:
            return "generate_answer"
        if can_retry:
            return "rewrite_document_queries"
        return "insufficient_response"

    if profile.source_policy == "document_bound":
        if sufficient:
            return "generate_answer"
        if can_retry:
            return "rewrite_document_queries"
        return _last_document_step(state)

    if sufficient and not needs_fresh:
        return "generate_answer"
    if needs_fresh and profile.web_for_freshness:
        return "decide_web_search"
    if can_retry:
        return "rewrite_document_queries"
    if profile.web_on_document_gap:
        return "decide_web_search"
    return "insufficient_response"


def _legacy_route_after_grade(state: RAGState) -> str:
    """Stage A evidence-grade route retained for immediate recovery."""
    if state.get("failure_reason"):
        return "insufficient_response"
    mode = state.get("retrieval_mode", "fallback")
    sufficient = state.get("evidence_sufficient", False)
    rewrite_count = state.get("rewrite_count", 0)
    retrieval_round = state.get("document_retrieval_round", 0)
    needs_fresh = state.get("needs_fresh_information", False)
    if state.get("knowledge_policy") == "model_primary" and not needs_fresh:
        return "generate_answer"
    if mode == "hybrid":
        return "grade_and_merge_evidence"
    can_retry = (
        retrieval_round < settings.max_retrieval_rounds
        and rewrite_count < settings.max_rewrites
    )
    if (
        state.get("source_lock") == "named_document"
        and mode == "fallback"
        and not state.get("allow_supplement", False)
    ):
        if sufficient:
            return "generate_answer"
        if can_retry:
            return "rewrite_document_queries"
        return "insufficient_response"
    if mode == "documents":
        if sufficient:
            return "generate_answer"
        if can_retry:
            return "rewrite_document_queries"
        return _last_document_step(state)
    if sufficient and not needs_fresh:
        return "generate_answer"
    if needs_fresh:
        return "decide_web_search"
    if can_retry:
        return "rewrite_document_queries"
    return "decide_web_search"


# ── Route after rewrite_document_queries ────────────────────────────────

def route_after_rewrite(state: RAGState) -> str:
    """After rewriting queries, go back to retrieve_documents if under limits."""
    if state.get("failure_reason"):
        return "insufficient_response"
    return "retrieve_documents"


# ── Route after decide_web_search ───────────────────────────────────────

def route_after_decide_web(state: RAGState) -> str:
    """go_web==True → plan_web_queries, else → insufficient_response."""
    if state.get("failure_reason"):
        return "insufficient_response"
    go_web = state.get("web_attempted", False)
    if go_web:
        return "plan_web_queries"
    return "insufficient_response"


# ── Route after plan_web_queries ────────────────────────────────────────

def route_after_plan_web(state: RAGState) -> str:
    """Always → web_search."""
    if state.get("failure_reason"):
        return "insufficient_response"
    if local_sources_only(state.get("original_question", "")):
        return "insufficient_response"
    return "web_search"


# ── Route after web_search ──────────────────────────────────────────────

def route_after_web_search(state: RAGState) -> str:
    """Always → grade_and_merge_evidence."""
    if state.get("failure_reason"):
        return "insufficient_response"
    return "grade_and_merge_evidence"


# ── Route after grade_and_merge_evidence ────────────────────────────────

def route_after_merge(state: RAGState) -> str:
    """sufficient → generate_answer, else → insufficient_response."""
    if state.get("failure_reason"):
        return "insufficient_response"
    profile = active_mode_profile(state.get("retrieval_mode", "fallback"))
    if "react_started_at" in state or (profile is not None and profile.mode == "hybrid"):
        return (
            "generate_answer"
            if state.get("relevant_evidence")
            else "insufficient_response"
        )
    sufficient = state.get("evidence_sufficient", False)
    if sufficient or state.get("knowledge_policy") == "model_primary":
        return "generate_answer"
    return "insufficient_response"


# ── Route after generate_answer ─────────────────────────────────────────

def route_after_generate(state: RAGState) -> str:
    """Proceed to citation extraction after the streamed body completes."""
    if state.get("failure_reason"):
        return "persist_result"
    return "extract_citations"


def route_after_extract(state: RAGState) -> str:
    """Validate extracted metadata, or persist a strict extraction failure."""
    if state.get("failure_reason"):
        return "persist_result"
    return "validate_citations"


# ── Route after validate_citations ──────────────────────────────────────

def route_after_validate(state: RAGState) -> str:
    """valid → persist_result, else → repair_answer."""
    if state.get("failure_reason"):
        return "persist_result"
    valid = state.get("citation_valid", False)
    if valid:
        return "persist_result"
    return "repair_answer"


# ── Route after repair_answer ───────────────────────────────────────────

def route_after_repair(state: RAGState) -> str:
    """valid → persist_result, else → insufficient_response (only one repair attempt)."""
    if state.get("failure_reason"):
        return "persist_result"
    valid = state.get("citation_valid", False)
    if valid:
        return "persist_result"
    return "insufficient_response"


# ── Route after direct_response / insufficient_response ─────────────────

def route_after_direct(state: RAGState) -> str:
    """Always → persist_result."""
    return "persist_result"


def route_after_insufficient(state: RAGState) -> str:
    """Always → persist_result."""
    return "persist_result"
