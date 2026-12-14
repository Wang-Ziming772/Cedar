"""Regression tests for production blockers found during the deployment review."""

from __future__ import annotations

from typing import TypedDict
from unittest.mock import MagicMock

import pytest
from langchain_core.documents import Document as LangChainDocument
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.agent.nodes as agent_nodes
from app.agent.nodes import (
    _build_numbered_evidence_text,
    _cap_web_evidence_for_context,
    _classify_standalone_question,
    _coverage_document_queries,
    _detect_answer_detail,
    _document_gap_status,
    _ensure_document_structure_coverage,
    _ensure_evidence_coverage,
    _named_document_gap_message,
    _retrieval_kwargs,
    _summary_budget,
    make_grade_document_evidence_node,
    make_insufficient_response_node,
    make_plan_document_queries_node,
    make_prepare_question_node,
    make_retrieve_documents_node,
    make_validate_scope_node,
)
from app.agent.routing import (
    route_after_grade,
    route_after_plan,
    route_after_prepare,
    route_after_retrieve,
)
from app.core.config import settings
from app.db.base import Base
from app.db.models.document import Document
from app.db.models.knowledge_base import KnowledgeBase
from app.db.models.partition_member import PartitionMember
from app.llm.ollama import OllamaIntentDecision
from app.llm.token_budget import TokenBudget


class _CheckpointState(TypedDict):
    value: int


def test_evidence_grading_preview_bounds_each_web_source_without_truncating_documents() -> None:
    """Long web pages must not make the evidence-grading prompt unbounded."""
    prompt = _build_numbered_evidence_text(
        [
            {
                "source_type": "document",
                "title": "Local notes",
                "content": "document evidence stays complete",
            },
            {
                "source_type": "web",
                "title": "Long web page",
                "url": "https://example.test/long",
                "content": "甲" * 50_000,
            },
            {
                "source_type": "web",
                "title": "Another long web page",
                "url": "https://example.test/another",
                "content": "乙" * 50_000,
            },
        ],
        web_content_char_limit=2000,
    )

    assert "document evidence stays complete" in prompt
    assert prompt.count("甲") == 2000
    assert prompt.count("乙") == 2000
    assert "[truncated for relevance scoring]" in prompt


@pytest.mark.asyncio
async def test_named_document_lock_discards_a_hallucinated_acronym_expansion() -> None:
    """A router rewrite cannot turn the DSAP paper into a different topic."""

    class IncorrectAcronymRouter:
        calls = 0

        async def classify(self, **_kwargs) -> OllamaIntentDecision:
            self.calls += 1
            return OllamaIntentDecision(
                intent="knowledge_query",
                standalone_question="请总结 DSAP（DeepSeek Agentic Prompting）论文。",
                needs_fresh_information=False,
                requires_document_retrieval=True,
                retrieval_scope="focused",
                knowledge_policy="model_primary",
                task_type="analysis",
                answer_sections=["核心概念", "机制"],
            )

    state = {
        "original_question": "请详细整理 dsap 这篇文章",
        "retrieval_mode": "fallback",
        "source_lock": "named_document",
        "target_document_ids": ["dsap-doc"],
        "target_document_names": ["DSAP_AAAI2026.pdf"],
        "protected_aliases": ["dsap", "dsap_aaai2026", "dsap_aaai2026.pdf"],
        "available_document_names": ["DSAP_AAAI2026.pdf"],
        "messages": [],
    }

    router = IncorrectAcronymRouter()
    prepared = await make_prepare_question_node(
        None, intent_router=router  # type: ignore[arg-type]
    )(state)

    assert router.calls == 0
    assert prepared["standalone_question"] == state["original_question"]
    assert prepared["knowledge_policy"] == "strict_sources"

    planned = await make_plan_document_queries_node(None)(state | prepared)  # type: ignore[arg-type]

    assert planned["document_queries"]
    assert all("DSAP_AAAI2026.pdf" in query for query in planned["document_queries"])


def test_answer_context_caps_web_evidence_without_mutating_full_source() -> None:
    web_source = {
        "source_type": "web",
        "title": "Long web page",
        "content": "甲" * 50_000,
    }
    document_source = {
        "source_type": "document",
        "title": "Local notes",
        "content": "document evidence stays complete",
    }

    bounded = _cap_web_evidence_for_context(
        [web_source, document_source],
        web_content_char_limit=2000,
    )

    assert web_source["content"] == "甲" * 50_000
    assert bounded[0]["content"] == "甲" * 2000
    assert bounded[1] is document_source


@pytest.fixture
async def agent_session_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'agent.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_document_retrieval_discards_non_ready_and_orphaned_chunks(
    agent_session_factory,
) -> None:
    async with agent_session_factory() as db:
        db.add(
            KnowledgeBase(
                id="kb-retrieval",
                partition_id="partition-1",
                name="Retrieval",
                embedding_model="BAAI/bge-m3",
                embedding_dimension=1024,
                created_by="user-1",
            )
        )
        for document_id, status in (
            ("doc-ready", "ready"),
            ("doc-deleting", "deleting"),
        ):
            db.add(
                Document(
                    id=document_id,
                    partition_id="partition-1",
                    knowledge_base_id="kb-retrieval",
                    uploaded_by="user-1",
                    original_name=f"{document_id}.txt",
                    stored_path=f"partition-1/kb-retrieval/{document_id}.txt",
                    mime_type="text/plain",
                    size_bytes=1,
                    sha256=document_id.ljust(64, "0"),
                    status=status,
                )
            )
        await db.commit()

    class Retriever:
        async def retrieve(self, **_kwargs):
            return [
                LangChainDocument(
                    page_content=document_id,
                    metadata={
                        "document_id": document_id,
                        "chunk_id": f"chunk-{document_id}",
                    },
                )
                for document_id in ("doc-ready", "doc-deleting", "doc-orphaned")
            ]

    node = make_retrieve_documents_node(Retriever(), agent_session_factory)
    result = await node(
        {
            "document_queries": ["test"],
            "partition_id": "partition-1",
            "knowledge_base_ids": ["kb-retrieval"],
            "document_retrieval_round": 0,
            "intent": "knowledge_query",
        }
    )

    assert [
        item["document_id"] for item in result["document_evidence"]
    ] == ["doc-ready"]


@pytest.mark.asyncio
async def test_named_document_retrieval_passes_the_exact_document_id_to_retrievers(
    agent_session_factory,
) -> None:
    """A named document must be filtered before retrieval ranking happens."""
    async with agent_session_factory() as db:
        db.add(
            KnowledgeBase(
                id="kb-named",
                partition_id="partition-1",
                name="Named",
                embedding_model="BAAI/bge-m3",
                embedding_dimension=1024,
                created_by="user-1",
            )
        )
        db.add(
            Document(
                id="doc-dsap",
                partition_id="partition-1",
                knowledge_base_id="kb-named",
                uploaded_by="user-1",
                original_name="DSAP_AAAI2026.pdf",
                stored_path="partition-1/kb-named/dsap.pdf",
                mime_type="application/pdf",
                size_bytes=1,
                sha256="d" * 64,
                status="ready",
            )
        )
        await db.commit()

    class Retriever:
        received_document_ids: list[str] | None = None

        async def retrieve(self, **kwargs):
            self.received_document_ids = kwargs.get("document_ids")
            return [
                LangChainDocument(
                    page_content="DSAP evidence",
                    metadata={"document_id": "doc-dsap", "chunk_id": "chunk-dsap"},
                )
            ]

    retriever = Retriever()
    result = await make_retrieve_documents_node(retriever, agent_session_factory)(
        {
            "document_queries": ["DSAP_AAAI2026.pdf overview"],
            "partition_id": "partition-1",
            "knowledge_base_ids": ["kb-named"],
            "target_document_ids": ["doc-dsap"],
            "source_lock": "named_document",
            "document_retrieval_round": 0,
            "intent": "knowledge_query",
        }
    )

    assert retriever.received_document_ids == ["doc-dsap"]
    assert [item["document_id"] for item in result["document_evidence"]] == ["doc-dsap"]


@pytest.mark.asyncio
async def test_revalidation_keeps_prior_evidence_but_named_lock_filters_another_document(
    agent_session_factory,
) -> None:
    async with agent_session_factory() as db:
        db.add(KnowledgeBase(
            id="kb-snapshot", partition_id="partition-1", name="Snapshot",
            embedding_model="BAAI/bge-m3", embedding_dimension=1024, created_by="user-1",
        ))
        db.add(Document(
            id="doc-current", partition_id="partition-1", knowledge_base_id="kb-snapshot",
            uploaded_by="user-1", original_name="Current.pdf",
            stored_path="partition-1/kb-snapshot/current.pdf", mime_type="application/pdf",
            size_bytes=1, sha256="c" * 64, status="ready",
        ))
        await db.commit()

    class Retriever:
        async def retrieve(self, **_kwargs):
            return [LangChainDocument(
                page_content="Current document evidence",
                metadata={"document_id": "doc-current", "chunk_id": "chunk-current"},
            )]

    result = await make_retrieve_documents_node(Retriever(), agent_session_factory)({
        "document_queries": ["Current.pdf verify"],
        "partition_id": "partition-1",
        "knowledge_base_ids": ["kb-snapshot"],
        "target_document_ids": ["doc-current"],
        "source_lock": "named_document",
        "document_retrieval_round": 0,
        "intent": "knowledge_query",
        "prior_document_evidence": [{
            "evidence_id": "document:doc-old:chunk:old", "source_type": "document",
            "document_id": "doc-old", "chunk_id": "old", "content": "Old evidence",
        }],
    })

    assert [item["document_id"] for item in result["document_evidence"]] == ["doc-current"]


@pytest.mark.asyncio
async def test_scope_inherits_single_prior_cited_document_for_anaphoric_revalidation(
    agent_session_factory,
) -> None:
    async with agent_session_factory() as db:
        db.add(PartitionMember(
            partition_id="partition-1",
            user_id="user-1",
            role="viewer",
        ))
        db.add(KnowledgeBase(
            id="kb-scope", partition_id="partition-1", name="Scope",
            embedding_model="BAAI/bge-m3", embedding_dimension=1024,
            created_by="user-1",
        ))
        for document_id, original_name in (
            ("doc-dsap", "DSAP_AAAI2026.pdf"),
            ("doc-unrelated", "DEVELOPMENT_TECHNICAL_SPEC.md"),
        ):
            db.add(Document(
                id=document_id,
                partition_id="partition-1",
                knowledge_base_id="kb-scope",
                uploaded_by="user-1",
                original_name=original_name,
                stored_path=f"partition-1/kb-scope/{document_id}",
                mime_type="application/octet-stream",
                size_bytes=1,
                sha256=("d" if document_id == "doc-dsap" else "u") * 64,
                status="ready",
            ))
        await db.commit()

    result = await make_validate_scope_node(agent_session_factory)({
        "partition_id": "partition-1",
        "user_id": "user-1",
        "knowledge_base_ids": ["kb-scope"],
        "original_question": "请重新核验上一条回答；这篇论文是否明确披露训练数据来源？",
        "prior_document_evidence": [{
            "evidence_id": "document:doc-dsap:chunk:c1",
            "source_type": "document",
            "document_id": "doc-dsap",
            "chunk_id": "c1",
            "content": "Previously cited DSAP evidence",
        }],
    })

    assert result["source_lock"] == "named_document"
    assert result["target_document_ids"] == ["doc-dsap"]
    assert result["target_document_names"] == ["DSAP_AAAI2026.pdf"]


@pytest.mark.asyncio
async def test_revalidation_admits_a_ready_prior_document_chunk_once(
    agent_session_factory,
) -> None:
    async with agent_session_factory() as db:
        db.add(KnowledgeBase(
            id="kb-prior", partition_id="partition-1", name="Prior",
            embedding_model="BAAI/bge-m3", embedding_dimension=1024, created_by="user-1",
        ))
        db.add(Document(
            id="doc-prior", partition_id="partition-1", knowledge_base_id="kb-prior",
            uploaded_by="user-1", original_name="Prior.pdf",
            stored_path="partition-1/kb-prior/prior.pdf", mime_type="application/pdf",
            size_bytes=1, sha256="p" * 64, status="ready",
        ))
        await db.commit()

    class Retriever:
        async def retrieve(self, **_kwargs):
            return [LangChainDocument(
                page_content="New retrieval of the same chunk",
                metadata={
                    "document_id": "doc-prior",
                    "chunk_id": "chunk-prior",
                    "query_matches": ["Prior.pdf revalidate"],
                    "rrf_score": 0.75,
                },
            )]

        async def retrieve_exact_chunks(self, **_kwargs):
            return [LangChainDocument(
                page_content="New retrieval of the same chunk",
                metadata={"document_id": "doc-prior", "chunk_id": "chunk-prior"},
            )]

    result = await make_retrieve_documents_node(Retriever(), agent_session_factory)({
        "document_queries": ["Prior.pdf revalidate"],
        "partition_id": "partition-1",
        "knowledge_base_ids": ["kb-prior"],
        "document_retrieval_round": 0,
        "intent": "knowledge_query",
        "prior_document_evidence": [{
            "evidence_id": "document:doc-prior:chunk:chunk-prior",
            "source_type": "document",
            "document_id": "doc-prior",
            "chunk_id": "chunk-prior",
            "content": "Prior cited source text",
        }],
    })

    assert [item["content"] for item in result["document_evidence"]] == [
        "New retrieval of the same chunk"
    ]
    assert result["document_evidence"][0]["query_matches"] == [
        "Prior.pdf revalidate"
    ]
    assert result["document_evidence"][0]["score"] == 0.75


@pytest.mark.asyncio
async def test_rewritten_retrieval_replaces_a_prior_snapshot_copy(
    agent_session_factory,
) -> None:
    async with agent_session_factory() as db:
        db.add(KnowledgeBase(
            id="kb-rewrite", partition_id="partition-1", name="Rewrite",
            embedding_model="BAAI/bge-m3", embedding_dimension=1024, created_by="user-1",
        ))
        db.add(Document(
            id="doc-rewrite", partition_id="partition-1", knowledge_base_id="kb-rewrite",
            uploaded_by="user-1", original_name="Rewrite.pdf",
            stored_path="partition-1/kb-rewrite/rewrite.pdf", mime_type="application/pdf",
            size_bytes=1, sha256="r" * 64, status="ready",
        ))
        await db.commit()

    class Retriever:
        async def retrieve(self, **_kwargs):
            return [LangChainDocument(
                page_content="Current result from the rewritten query",
                metadata={
                    "document_id": "doc-rewrite",
                    "chunk_id": "chunk-rewrite",
                    "query_matches": ["rewritten focused query"],
                    "rrf_score": 0.82,
                },
            )]

        async def retrieve_exact_chunks(self, **_kwargs):
            return []

    result = await make_retrieve_documents_node(Retriever(), agent_session_factory)({
        "document_queries": ["rewritten focused query"],
        "partition_id": "partition-1",
        "knowledge_base_ids": ["kb-rewrite"],
        "document_retrieval_round": 1,
        "intent": "knowledge_query",
        "document_evidence": [{
            "evidence_id": "document:doc-rewrite:chunk:chunk-rewrite",
            "source_type": "document",
            "document_id": "doc-rewrite",
            "chunk_id": "chunk-rewrite",
            "content": "Current text verified from the prior snapshot",
            "is_prior_snapshot": True,
            "query_matches": [],
            "score": 0.0,
        }],
    })

    assert len(result["document_evidence"]) == 1
    assert result["document_evidence"][0]["content"] == (
        "Current result from the rewritten query"
    )
    assert result["document_evidence"][0]["query_matches"] == [
        "rewritten focused query"
    ]
    assert result["document_evidence"][0]["score"] == 0.82
    assert not result["document_evidence"][0].get("is_prior_snapshot", False)


@pytest.mark.asyncio
async def test_revalidation_uses_a_current_exact_chunk_instead_of_snapshot_text(
    agent_session_factory,
) -> None:
    """A previous quote is only an anchor: the current index owns the content."""
    async with agent_session_factory() as db:
        db.add(KnowledgeBase(
            id="kb-exact", partition_id="partition-1", name="Exact",
            embedding_model="BAAI/bge-m3", embedding_dimension=1024, created_by="user-1",
        ))
        db.add(Document(
            id="doc-exact", partition_id="partition-1", knowledge_base_id="kb-exact",
            uploaded_by="user-1", original_name="Exact.pdf",
            stored_path="partition-1/kb-exact/exact.pdf", mime_type="application/pdf",
            size_bytes=1, sha256="e" * 64, status="ready",
        ))
        await db.commit()

    class Retriever:
        async def retrieve(self, **_kwargs):
            return []

        async def retrieve_exact_chunks(self, **kwargs):
            assert kwargs["chunk_ids"] == ["chunk-exact"]
            return [LangChainDocument(
                page_content="Current indexed source text",
                metadata={
                    "document_id": "doc-exact",
                    "chunk_id": "chunk-exact",
                    "content_sha256": "current-sha",
                },
            )]

    result = await make_retrieve_documents_node(Retriever(), agent_session_factory)({
        "document_queries": ["revalidate Exact.pdf"],
        "partition_id": "partition-1",
        "knowledge_base_ids": ["kb-exact"],
        "document_retrieval_round": 0,
        "intent": "knowledge_query",
        "prior_document_evidence": [{
            "evidence_id": "document:doc-exact:chunk:chunk-exact",
            "source_type": "document",
            "document_id": "doc-exact",
            "chunk_id": "chunk-exact",
            "content": "Outdated snapshot text",
            "content_sha256": "old-sha",
        }],
    })

    assert [item["content"] for item in result["document_evidence"]] == [
        "Current indexed source text"
    ]


@pytest.mark.asyncio
async def test_revalidation_drops_a_snapshot_chunk_missing_from_the_current_index(
    agent_session_factory,
) -> None:
    class Retriever:
        async def retrieve(self, **_kwargs):
            return []

        async def retrieve_exact_chunks(self, **_kwargs):
            return []

    result = await make_retrieve_documents_node(Retriever(), agent_session_factory)({
        "document_queries": ["revalidate Missing.pdf"],
        "partition_id": "partition-1",
        "knowledge_base_ids": ["kb-missing"],
        "document_retrieval_round": 0,
        "intent": "knowledge_query",
        "prior_document_evidence": [{
            "evidence_id": "document:doc-missing:chunk:chunk-missing",
            "source_type": "document",
            "document_id": "doc-missing",
            "chunk_id": "chunk-missing",
            "content": "Stale content must not be reused",
        }],
    })

    assert result["document_evidence"] == []


def test_named_document_gap_never_uses_external_sources_without_consent() -> None:
    base_state = {
        "source_lock": "named_document",
        "evidence_sufficient": False,
        "rewrite_count": settings.max_rewrites,
        "document_retrieval_round": settings.max_retrieval_rounds,
        "needs_fresh_information": False,
        "knowledge_policy": "strict_sources",
    }

    assert (
        route_after_grade(base_state | {"retrieval_mode": "documents"})
        == "insufficient_response"
    )
    assert route_after_grade(base_state | {"retrieval_mode": "fallback"}) == "insufficient_response"
    assert route_after_grade(
        base_state | {"retrieval_mode": "fallback", "allow_supplement": True}
    ) == "generate_answer"


def test_ambiguous_named_document_stops_before_any_model_or_retrieval() -> None:
    assert route_after_prepare(
        {"source_lock": "ambiguous", "intent": "knowledge_query"}
    ) == "insufficient_response"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode_strategy_v2", [False, True])
async def test_named_document_gap_returns_a_consent_request_without_calling_a_model(
    monkeypatch,
    mode_strategy_v2: bool,
) -> None:
    monkeypatch.setattr(
        settings, "agent_mode_strategy_v2_enabled", mode_strategy_v2
    )
    class ModelMustNotRun:
        async def ainvoke(self, *_args, **_kwargs):  # pragma: no cover - guard rail
            raise AssertionError("a document-bound gap must not invent an answer")

    result = await make_insufficient_response_node(ModelMustNotRun())(
        {
            "run_id": "run-dsap",
            "original_question": "请详细整理 DSAP 文章",
            "source_lock": "named_document",
            "target_document_names": ["DSAP_AAAI2026.pdf"],
            "retrieval_mode": "fallback",
            "allow_supplement": False,
            "response_language": "zh-CN",
            "answer_detail": "standard",
            "answer_sections": [],
            "messages": [],
        }
    )

    assert "DSAP_AAAI2026.pdf" in result["draft_answer"]
    assert "补充" in result["draft_answer"]
    assert result["supplement_request"] == {
        "status": "required",
        "source_run_id": "run-dsap",
        "original_question": "请详细整理 DSAP 文章",
        "target_document_names": ["DSAP_AAAI2026.pdf"],
    }


@pytest.mark.asyncio
async def test_async_sqlite_checkpointer_supports_ainvoke(tmp_path) -> None:
    builder = StateGraph(_CheckpointState)
    builder.add_node("increment", lambda state: {"value": state["value"] + 1})
    builder.add_edge(START, "increment")
    builder.add_edge("increment", END)

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.db")) as saver:
        await saver.setup()
        graph = builder.compile(checkpointer=saver)
        result = await graph.ainvoke(
            {"value": 1},
            {"configurable": {"thread_id": "test-run"}},
        )

    assert result["value"] == 2


def test_hybrid_retrieval_uses_deterministic_sequence() -> None:
    state = {"retrieval_mode": "hybrid"}

    assert route_after_plan(state) == "retrieve_documents"
    assert route_after_retrieve(state) == "plan_web_queries"


def test_failure_routes_to_terminal_response() -> None:
    state = {"failure_reason": "retrieval failed", "intent": "knowledge_query"}

    assert route_after_prepare(state) == "insufficient_response"
    assert route_after_plan(state) == "insufficient_response"
    assert route_after_retrieve(state) == "insufficient_response"


def test_web_evidence_budget_does_not_shadow_evidence_variable() -> None:
    evidence = [
        {
            "source_type": "web",
            "url": "https://example.com/one",
            "content": "first source",
        },
        {
            "source_type": "web",
            "url": "https://example.com/two",
            "content": "second source",
        },
    ]

    selected, token_count = TokenBudget.fit_evidence_within_budget(
        question="question",
        ranked_evidence=evidence,
        system_prompt="system",
    )

    assert selected == evidence
    assert token_count > 0


def test_hybrid_budget_keeps_documents_at_least_half_of_selected_context() -> None:
    evidence = [
        {
            "source_type": "document",
            "document_id": "doc-1",
            "content": "document evidence " * 20,
        },
        *[
            {
                "source_type": "web",
                "url": f"https://source-{index}.example/page",
                "content": "web evidence " * 20,
            }
            for index in range(4)
        ],
    ]

    selected, _ = TokenBudget.fit_evidence_within_budget(
        question="question",
        ranked_evidence=evidence,
        system_prompt="system",
    )
    document_tokens = sum(
        TokenBudget.count_tokens(item["content"])
        for item in selected
        if item["source_type"] == "document"
    )
    web_tokens = sum(
        TokenBudget.count_tokens(item["content"])
        for item in selected
        if item["source_type"] == "web"
    )

    assert document_tokens >= web_tokens


def test_explicit_document_ratio_overrides_the_legacy_budget_default() -> None:
    """A mode profile ratio must control real mixed-source evidence fitting."""
    evidence = [
        {
            "source_type": "document",
            "document_id": "doc-profile",
            "content": "document evidence " * 20,
        },
        *[
            {
                "source_type": "web",
                "url": f"https://ratio-{index}.example/page",
                "content": "web evidence " * 20,
            }
            for index in range(3)
        ],
    ]

    selected, _ = TokenBudget.fit_evidence_within_budget(
        question="question",
        ranked_evidence=evidence,
        system_prompt="system",
        minimum_document_ratio=0.75,
    )

    document_tokens = sum(
        TokenBudget.count_tokens(item["content"])
        for item in selected
        if item["source_type"] == "document"
    )
    total_tokens = sum(TokenBudget.count_tokens(item["content"]) for item in selected)
    assert total_tokens > 0
    assert document_tokens / total_tokens >= 0.75


def test_summary_budget_can_cover_configured_chunks_from_one_document() -> None:
    evidence = [
        {
            "source_type": "document",
            "document_id": "meeting-notes",
            "content": f"Meeting decision {index}",
        }
        for index in range(settings.summary_max_chunks_per_document)
    ]

    ordinary, _ = TokenBudget.fit_evidence_within_budget(
        question="What decisions were made?",
        ranked_evidence=evidence,
        system_prompt="system",
    )
    complete, _ = TokenBudget.fit_evidence_within_budget(
        question="Summarize every decision.",
        ranked_evidence=evidence,
        system_prompt="system",
        max_context_tokens=settings.summary_max_context_tokens,
        max_chunks_per_document=settings.summary_max_chunks_per_document,
    )

    assert len(ordinary) == settings.max_chunks_per_document
    assert len(complete) == settings.summary_max_chunks_per_document


def test_ordinary_document_chunk_cap_comes_from_settings(monkeypatch) -> None:
    monkeypatch.setattr(settings, "max_chunks_per_document", 2)
    evidence = [
        {
            "source_type": "document",
            "document_id": "doc-configurable",
            "content": f"Evidence {index}",
        }
        for index in range(5)
    ]

    selected, _ = TokenBudget.fit_evidence_within_budget(
        question="Question",
        ranked_evidence=evidence,
        system_prompt="System",
    )

    assert len(selected) == 2


def test_explicit_itemized_request_uses_summary_coverage_mode() -> None:
    intent, needs_fresh = _classify_standalone_question("List all decisions in the meeting notes.")

    assert intent == "summary"
    assert needs_fresh is False


def test_explicit_detail_request_uses_expanded_context_budget() -> None:
    detail = _detect_answer_detail(
        "请详细介绍 MoE 架构以及背后的数学原理",
        intent="knowledge_query",
        retrieval_scope="focused",
    )

    assert detail == "detailed"
    assert _summary_budget("knowledge_query", "focused", detail) == {
        "max_context_tokens": settings.detailed_max_context_tokens,
        "max_chunks_per_document": settings.detailed_max_chunks_per_document,
    }


def test_complete_request_uses_exhaustive_depth() -> None:
    assert (
        _detect_answer_detail(
            "请列出会议中提出的所有要点",
            intent="summary",
            retrieval_scope="document_wide",
        )
        == "exhaustive"
    )


def test_answer_outline_expands_into_bounded_coverage_queries(monkeypatch) -> None:
    monkeypatch.setattr(settings, "agent_coverage_max_queries", 4)

    queries = _coverage_document_queries(
        "Explain CNN",
        ["core concept", "mathematical derivation", "backpropagation", "examples"],
    )

    assert queries == [
        "Explain CNN",
        "Explain CNN\nCoverage focus: core concept",
        "Explain CNN\nCoverage focus: mathematical derivation",
        "Explain CNN\nCoverage focus: backpropagation",
    ]


def test_coverage_selection_restores_missing_query_representatives(monkeypatch) -> None:
    monkeypatch.setattr(settings, "agent_coverage_min_evidence", 3)
    candidates = [
        {"chunk_id": "a", "source_type": "document", "query_matches": ["q1"]},
        {"chunk_id": "b", "source_type": "document", "query_matches": ["q2"]},
        {"chunk_id": "c", "source_type": "document", "query_matches": ["q3"]},
        {"chunk_id": "d", "source_type": "document", "query_matches": ["q1"]},
    ]

    selected, added = _ensure_evidence_coverage([candidates[0]], candidates, ["q1", "q2", "q3"])

    assert [item["chunk_id"] for item in selected] == ["a", "b", "c"]
    assert added == 2


def test_document_structure_coverage_keeps_only_local_adjacent_context() -> None:
    candidates = [
        {
            "document_id": "doc-1", "chunk_id": "a", "chunk_index": 4,
            "section": "Method", "source_type": "document",
        },
        {
            "document_id": "doc-1", "chunk_id": "b", "chunk_index": 5,
            "section": "Method", "source_type": "document",
        },
        {
            "document_id": "doc-1", "chunk_id": "c", "chunk_index": 12,
            "section": "Results", "source_type": "document",
        },
    ]

    selected, added = _ensure_document_structure_coverage([candidates[0]], candidates)

    assert [item["chunk_id"] for item in selected] == ["a", "b"]
    assert added == 1


def test_document_structure_coverage_does_not_mix_a_different_named_document() -> None:
    candidates = [
        {
            "document_id": "doc-1", "chunk_id": "a", "chunk_index": 4,
            "section": "Method", "source_type": "document",
        },
        {
            "document_id": "doc-2", "chunk_id": "b", "chunk_index": 5,
            "section": "Other", "source_type": "document",
        },
    ]

    selected, added = _ensure_document_structure_coverage([candidates[0]], candidates)

    assert [item["chunk_id"] for item in selected] == ["a"]
    assert added == 0


@pytest.mark.asyncio
async def test_document_grade_fetches_current_neighbors_for_named_document_coverage(
    monkeypatch,
) -> None:
    async def grade_selected_anchor(*_args, **_kwargs):
        return (
            agent_nodes.EvidenceGrade(
                relevant_evidence_ids=["0"],
                sufficient=True,
                freshness_covered=True,
                missing_information=[],
            ),
            {},
        )

    class StructureRetriever:
        calls: list[dict] = []

        async def retrieve_structure_chunks(self, **kwargs):
            self.calls.append(kwargs)
            return [
                LangChainDocument(
                    page_content="Adjacent context",
                    metadata={
                        "document_id": "doc-one", "chunk_id": "chunk-5",
                        "chunk_index": 5, "section": "Method",
                    },
                ),
                LangChainDocument(
                    page_content="Result table",
                    metadata={
                        "document_id": "doc-one", "chunk_id": "chunk-12",
                        "chunk_index": 12, "section": "Results",
                    },
                ),
            ]

    monkeypatch.setattr(agent_nodes, "structured_output_with_retry", grade_selected_anchor)
    retriever = StructureRetriever()
    result = await make_grade_document_evidence_node(MagicMock(), retriever)({
        "standalone_question": "Explain the named paper",
        "intent": "summary",
        "retrieval_scope": "document_wide",
        "source_lock": "named_document",
        "partition_id": "partition-1",
        "knowledge_base_ids": ["kb-one"],
        "document_evidence": [{
            "source_type": "document", "document_id": "doc-one",
            "chunk_id": "chunk-4", "chunk_index": 4, "section": "Method",
            "content": "Selected evidence", "score": 0.9,
        }],
        "needs_fresh_information": False,
    })

    assert retriever.calls[0]["document_ids"] == ["doc-one"]
    assert [item["chunk_id"] for item in result["relevant_evidence"]] == [
        "chunk-4", "chunk-5",
    ]
    assert result["trace"][0]["structure_coverage_added"] == 1


def test_document_gap_status_distinguishes_unretrieved_from_not_covered() -> None:
    assert _document_gap_status([]) == "not_retrieved"
    assert _document_gap_status([
        {"source_type": "document", "content": "The method uses a transformer."}
    ]) == "not_covered"


def test_document_gap_status_accepts_an_explicit_non_disclosure_statement() -> None:
    assert _document_gap_status([
        {"source_type": "document", "content": "The paper does not disclose the training data."}
    ]) == "explicit_not_disclosed"


def test_document_gap_status_requires_the_non_disclosure_to_match_the_question() -> None:
    evidence = [{
        "source_type": "document",
        "content": "The paper does not disclose the training data.",
    }]

    assert (
        _document_gap_status(evidence, question="What are the model parameters?")
        == "not_covered"
    )
    assert (
        _document_gap_status(
            evidence, question="What training data does the paper disclose?"
        )
        == "explicit_not_disclosed"
    )


def test_named_document_gap_message_does_not_turn_a_retrieval_gap_into_a_document_claim() -> None:
    answer = _named_document_gap_message("DSAP_AAAI2026.pdf", [])

    assert "本轮未检索到" in answer
    assert "不等于原文没有说明" in answer


def test_document_wide_candidate_budget_is_independent_from_context_cap() -> None:
    assert _retrieval_kwargs(
        "summary", retrieval_scope="document_wide", answer_detail="exhaustive"
    ) == {
        "dense_top_k": settings.document_wide_retrieval_top_k,
        "sparse_top_k": settings.document_wide_retrieval_top_k,
    }
    assert _summary_budget("summary", "document_wide", "exhaustive") == {
        "max_context_tokens": settings.summary_max_context_tokens,
        "max_chunks_per_document": settings.summary_max_chunks_per_document,
    }
