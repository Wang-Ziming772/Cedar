"""Compile chat routing, research tool use, evidence selection, and answer persistence."""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.evidence_retry import make_restore_evidence_node
from app.agent.nodes import (
    make_context_response_node,
    make_decide_web_search_node,
    make_direct_response_node,
    make_extract_citations_node,
    make_generate_answer_node,
    make_grade_and_merge_evidence_node,
    make_grade_document_evidence_node,
    make_insufficient_response_node,
    make_persist_result_node,
    make_plan_document_queries_node,
    make_plan_web_queries_node,
    make_prepare_question_node,
    make_repair_answer_node,
    make_retrieve_documents_node,
    make_rewrite_document_queries_node,
    make_validate_citations_node,
    make_validate_scope_node,
    make_web_search_node,
)
from app.agent.react_controller import (
    make_react_action_node,
    make_react_decision_node,
    route_after_react_action,
    route_after_react_decision,
)
from app.agent.react_tools import ReactTools, document_citations_allowed, web_url_matches_hosts
from app.agent.routing import (
    route_after_decide_web,
    route_after_extract,
    route_after_generate,
    route_after_grade,
    route_after_merge,
    route_after_plan,
    route_after_plan_web,
    route_after_prepare,
    route_after_repair,
    route_after_retrieve,
    route_after_rewrite,
    route_after_validate,
    route_after_web_search,
)
from app.agent.state import RAGState
from app.agent.web_evidence import (
    classify_source_quality,
    detect_official_requirement,
    official_domains_for_question,
    verified_first_party_urls_for_question,
)
from app.core.config import settings
from app.llm.factory import LLMFactory
from app.llm.token_budget import TokenBudget


def build_graph(
    *,
    db_session_factory: async_sessionmaker[AsyncSession],
    hybrid_retriever: Any,
    web_search_service: Any,
    checkpointer: Any | None = None,
) -> Any:
    """Build and compile the full RAG agent StateGraph.

    Args:
        db_session_factory: Async callable returning an AsyncSession.
        hybrid_retriever: HybridRetriever instance.
        web_search_service: WebSearchService instance.
        checkpointer: Async-compatible LangGraph checkpointer.

    Returns:
        A compiled StateGraph ready for ainvoke/astream.
    """
    llm_factory = LLMFactory.get_instance()
    token_budget = TokenBudget()
    fast_llm = llm_factory.fast_model
    reasoning_llm = llm_factory.reasoning_model
    react_tools = ReactTools(hybrid_retriever, web_search_service, db_session_factory)

    def select_executor(state: RAGState) -> str:
        route = route_after_prepare(state)
        if (
            settings.research_executor == "react"
            and state.get("retrieval_mode") == "hybrid"
            and route in {"plan_document_queries", "plan_web_queries"}
        ):
            return "react_decision"
        return route

    # ── Create node functions via factories ───────────────────────────

    _validate_scope = make_validate_scope_node(db_session_factory)
    _prepare_question = make_prepare_question_node(
        fast_llm,
        intent_router=llm_factory.intent_router,
        classify_standalone_with_deepseek=not settings.ollama_intent_router_enabled,
    )
    _plan_document_queries = make_plan_document_queries_node(fast_llm)
    _retrieve_documents = make_retrieve_documents_node(
        hybrid_retriever,
        db_session_factory,
    )
    _grade_document_evidence = make_grade_document_evidence_node(
        fast_llm, hybrid_retriever
    )
    _rewrite_document_queries = make_rewrite_document_queries_node(fast_llm)
    _decide_web_search = make_decide_web_search_node()
    _plan_web_queries = make_plan_web_queries_node(fast_llm)
    _web_search = make_web_search_node(web_search_service, react_tools=react_tools)
    grade_evidence = make_grade_and_merge_evidence_node(
        fast_llm, token_budget, hybrid_retriever
    )

    async def _grade_and_merge_evidence(state: RAGState) -> dict:
        # The executor can use a result to discover leads even when the source is
        # outside the user's requested citation scope.
        if "react_started_at" in state:
            state = state.copy()
            if not document_citations_allowed(state):
                state["document_evidence"] = []
            question = state.get("original_question") or state.get("standalone_question", "")
            hosts = state.get("react_required_hosts", [])
            if hosts:
                state["web_evidence"] = [
                    item for item in state.get("web_evidence", [])
                    if web_url_matches_hosts(str(item.get("url") or ""), hosts)
                ]
            elif detect_official_requirement(question):
                domains = official_domains_for_question(question)
                first_party = verified_first_party_urls_for_question(question)
                state["web_evidence"] = [
                    item for item in state.get("web_evidence", [])
                    if classify_source_quality(
                        str(item.get("url") or ""),
                        official_domains=domains,
                        verified_first_party_urls=first_party,
                    ) in {"official", "first_party_platform"}
                ]
        return await grade_evidence(state)

    _generate_answer = make_generate_answer_node(reasoning_llm, token_budget, db_session_factory)
    # Marker resolution is local. Ambiguous key facts share one bounded review.
    _extract_citations = make_extract_citations_node()
    _validate_citations = make_validate_citations_node(fast_llm, db_session_factory)
    _repair_answer = make_repair_answer_node(reasoning_llm)
    _direct_response = make_direct_response_node(reasoning_llm)
    _context_response = make_context_response_node(reasoning_llm)
    _insufficient_response = make_insufficient_response_node(reasoning_llm)
    _persist_result = make_persist_result_node(db_session_factory)

    # ── Build graph ───────────────────────────────────────────────────

    graph = StateGraph(RAGState)

    # Register all agent nodes
    nodes: dict[str, Any] = {
        "validate_scope": _validate_scope,
        "restore_evidence": make_restore_evidence_node(db_session_factory, hybrid_retriever),
        "prepare_question": _prepare_question,
        "react_decision": make_react_decision_node(fast_llm, token_budget, react_tools),
        "react_action": make_react_action_node(react_tools),
        "plan_document_queries": _plan_document_queries,
        "retrieve_documents": _retrieve_documents,
        "grade_document_evidence": _grade_document_evidence,
        "rewrite_document_queries": _rewrite_document_queries,
        "decide_web_search": _decide_web_search,
        "plan_web_queries": _plan_web_queries,
        "web_search": _web_search,
        "grade_and_merge_evidence": _grade_and_merge_evidence,
        "generate_answer": _generate_answer,
        "extract_citations": _extract_citations,
        "validate_citations": _validate_citations,
        "repair_answer": _repair_answer,
        "direct_response": _direct_response,
        "context_response": _context_response,
        "insufficient_response": _insufficient_response,
        "persist_result": _persist_result,
    }
    for node_name, node in nodes.items():
        graph.add_node(node_name, node)

    # ── Edges ─────────────────────────────────────────────────────────

    # Entry
    graph.add_edge(START, "validate_scope")
    graph.add_conditional_edges(
        "validate_scope",
        lambda state: "restore_evidence" if state.get("retry_from_run_id") else "prepare_question",
        {"restore_evidence": "restore_evidence", "prepare_question": "prepare_question"},
    )
    graph.add_edge("restore_evidence", "generate_answer")

    # prepare_question → chitchat or knowledge query
    graph.add_conditional_edges(
        "prepare_question",
        select_executor,
        {
            "direct_response": "direct_response",
            "context_response": "context_response",
            "plan_document_queries": "plan_document_queries",
            "plan_web_queries": "plan_web_queries",
            "react_decision": "react_decision",
            "insufficient_response": "insufficient_response",
        },
    )

    graph.add_conditional_edges(
        "react_decision",
        route_after_react_decision,
        {
            "react_decision": "react_decision",
            "react_action": "react_action",
            "grade_and_merge_evidence": "grade_and_merge_evidence",
        },
    )
    graph.add_conditional_edges(
        "react_action",
        route_after_react_action,
        {
            "react_decision": "react_decision",
            "grade_and_merge_evidence": "grade_and_merge_evidence",
        },
    )

    # direct_response → persist_result → END
    graph.add_edge("direct_response", "persist_result")
    graph.add_edge("context_response", "persist_result")

    # Legacy workflows still plan and retrieve documents through their existing routes.
    graph.add_conditional_edges(
        "plan_document_queries",
        route_after_plan,
        {
            "retrieve_documents": "retrieve_documents",
            "insufficient_response": "insufficient_response",
        },
    )

    # retrieve_documents → grade (docs/fallback) or merge (hybrid)
    graph.add_conditional_edges(
        "retrieve_documents",
        route_after_retrieve,
        {
            "grade_document_evidence": "grade_document_evidence",
            "plan_web_queries": "plan_web_queries",
            "insufficient_response": "insufficient_response",
        },
    )

    # grade_document_evidence → answer / rewrite / decide_web / merge
    graph.add_conditional_edges(
        "grade_document_evidence",
        route_after_grade,
        {
            "generate_answer": "generate_answer",
            "rewrite_document_queries": "rewrite_document_queries",
            "decide_web_search": "decide_web_search",
            "grade_and_merge_evidence": "grade_and_merge_evidence",
            "insufficient_response": "insufficient_response",
        },
    )

    # rewrite → retrieve (loop back)
    graph.add_conditional_edges(
        "rewrite_document_queries",
        route_after_rewrite,
        {
            "retrieve_documents": "retrieve_documents",
            "insufficient_response": "insufficient_response",
        },
    )

    # decide_web_search → plan_web or insufficient
    graph.add_conditional_edges(
        "decide_web_search",
        route_after_decide_web,
        {
            "plan_web_queries": "plan_web_queries",
            "insufficient_response": "insufficient_response",
        },
    )

    # plan_web_queries → web_search, or terminate on failure
    graph.add_conditional_edges(
        "plan_web_queries",
        route_after_plan_web,
        {
            "web_search": "web_search",
            "insufficient_response": "insufficient_response",
        },
    )

    # web_search → merge, or terminate on failure
    graph.add_conditional_edges(
        "web_search",
        route_after_web_search,
        {
            "grade_and_merge_evidence": "grade_and_merge_evidence",
            "insufficient_response": "insufficient_response",
        },
    )

    # grade_and_merge_evidence → answer or insufficient
    graph.add_conditional_edges(
        "grade_and_merge_evidence",
        route_after_merge,
        {
            "generate_answer": "generate_answer",
            "insufficient_response": "insufficient_response",
        },
    )

    # generate_answer → validate, or terminate on failure
    graph.add_conditional_edges(
        "generate_answer",
        route_after_generate,
        {
            "extract_citations": "extract_citations",
            "persist_result": "persist_result",
        },
    )

    # Resolve markers, then verify claims before persisting the canonical answer.
    graph.add_conditional_edges(
        "extract_citations",
        route_after_extract,
        {
            "validate_citations": "validate_citations",
            "persist_result": "persist_result",
        },
    )

    # validate → persist or repair
    graph.add_conditional_edges(
        "validate_citations",
        route_after_validate,
        {
            "persist_result": "persist_result",
            "repair_answer": "repair_answer",
        },
    )

    # repair → persist or insufficient (only one repair attempt)
    graph.add_conditional_edges(
        "repair_answer",
        route_after_repair,
        {
            "persist_result": "persist_result",
        },
    )

    # insufficient → persist → END
    graph.add_edge("insufficient_response", "persist_result")
    graph.add_edge("persist_result", END)

    return graph.compile(checkpointer=checkpointer)
