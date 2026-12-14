"""Regression tests for reliability issues from the independent review."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import BackgroundTasks, UploadFile
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.datastructures import Headers

import app.agent.nodes as agent_nodes
import app.ingestion.indexer as indexer_module
import app.ingestion.service as ingestion_module
import app.services.document as document_module
import app.web_search.service as web_search_module
from app.agent.nodes import (
    make_direct_response_node,
    make_extract_citations_node,
    make_generate_answer_node,
    make_insufficient_response_node,
    make_plan_document_queries_node,
    make_plan_web_queries_node,
    make_prepare_question_node,
    make_repair_answer_node,
    make_validate_citations_node,
)
from app.agent.routing import route_after_grade, route_after_validate
from app.agent.schemas import (
    DocumentQueryPlan,
    WebQueryPlan,
)
from app.api.deps import CurrentUser, PartitionScope
from app.api.v1.auth import lookup_users
from app.core.config import settings
from app.core.errors import DuplicateDocumentError, ForbiddenError, RunInProgressError
from app.db.base import Base
from app.db.models.agent_run import AgentRun
from app.db.models.background_job import BackgroundJob
from app.db.models.conversation import Conversation
from app.db.models.document import Document
from app.db.models.knowledge_base import KnowledgeBase
from app.db.models.message import Message
from app.db.models.partition import Partition
from app.db.models.user import User
from app.db.models.web_search_cache import WebSearchCache
from app.ingestion.indexer import Indexer
from app.llm.retry import ainvoke_with_transient_retry
from app.llm.structured import _invoke_with_stage_timeout
from app.llm.token_budget import TokenBudget
from app.retrieval.fusion import HybridRetriever
from app.retrieval.sparse import FTSIndex, SparseRetriever, tokenize
from app.services.conversation import ConversationService
from app.services.document import DocumentService
from app.web_search.base import WebSearchResult
from app.web_search.service import WebSearchService, _normalize_query


@pytest.fixture
async def medium_db_factory(
    tmp_path,
) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'medium.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.mark.asyncio
async def test_generate_answer_always_applies_context_budget(monkeypatch) -> None:
    overhead = TokenBudget.count_tokens("question") + TokenBudget.count_tokens(
        agent_nodes.ANSWER_PROMPT
    )
    monkeypatch.setattr(settings, "max_context_tokens", overhead + 20)

    async def fake_markdown(*_args, **_kwargs):
        return "Supported answer【S1】"

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    node = make_generate_answer_node(MagicMock(), TokenBudget())
    result = await node({
        "standalone_question": "question",
        "relevant_evidence": [
            {
                "source_type": "document",
                "document_id": "doc-1",
                "content": "short quote",
            },
            {
                "source_type": "document",
                "document_id": "doc-2",
                "content": "x" * 10_000,
            },
        ],
    })

    assert [item["document_id"] for item in result["relevant_evidence"]] == ["doc-1"]
    cited = await make_extract_citations_node()(result)
    assert cited["citations"][0]["document_id"] == "doc-1"


@pytest.mark.asyncio
async def test_generate_answer_honors_ui_selected_language(monkeypatch) -> None:
    captured_messages = []

    async def fake_markdown(_llm, messages, **_kwargs):
        captured_messages.extend(messages)
        return "English response"

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    result = await make_generate_answer_node(MagicMock(), TokenBudget())({
        "standalone_question": "请介绍这个项目",
        "response_language": "en",
        "relevant_evidence": [{"content": "Project evidence", "source_type": "document"}],
    })

    assert result["draft_answer"] == "English response"
    assert "Respond in English" in captured_messages[0].content


@pytest.mark.asyncio
async def test_detailed_answer_expands_evidence_and_prompt(monkeypatch) -> None:
    captured_messages = []

    async def fake_markdown(_llm, messages, **_kwargs):
        captured_messages.extend(messages)
        return "Detailed response"

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    evidence = [
        {
            "source_type": "document",
            "document_id": "doc-1",
            "content": f"Detailed evidence section {index}",
        }
        for index in range(10)
    ]
    result = await make_generate_answer_node(MagicMock(), TokenBudget())(
        {
            "standalone_question": "Explain the architecture in detail",
            "intent": "knowledge_query",
            "retrieval_scope": "focused",
            "answer_detail": "detailed",
            "relevant_evidence": evidence,
        }
    )

    assert len(result["relevant_evidence"]) == 10
    assert "ANSWER DEPTH: Detailed" in captured_messages[0].content
    assert "KNOWLEDGE POLICY: Model-primary" in captured_messages[0].content


@pytest.mark.asyncio
async def test_answer_plan_is_passed_to_generation(monkeypatch) -> None:
    captured_messages = []

    async def fake_markdown(_llm, messages, **_kwargs):
        captured_messages.extend(messages)
        return "Planned answer"

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    await make_generate_answer_node(MagicMock(), TokenBudget())({
        "standalone_question": "Explain CNN",
        "answer_detail": "detailed",
        "knowledge_policy": "model_primary",
        "task_type": "pedagogical_explanation",
        "answer_sections": ["core concept", "mathematical derivation", "examples"],
        "relevant_evidence": [],
    })

    assert "ANSWER PLAN: core concept -> mathematical derivation -> examples" in (
        captured_messages[0].content
    )


@pytest.mark.asyncio
async def test_model_primary_generation_works_without_retrieved_evidence(monkeypatch) -> None:
    captured_messages = []

    async def fake_markdown(_llm, messages, **_kwargs):
        captured_messages.extend(messages)
        return "Complete CNN explanation"

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    result = await make_generate_answer_node(MagicMock(), TokenBudget())({
        "standalone_question": "Explain CNN mathematics in detail",
        "knowledge_policy": "model_primary",
        "answer_detail": "detailed",
        "relevant_evidence": [],
    })

    assert result["draft_answer"] == "Complete CNN explanation"
    assert result["citations"] == []
    assert "No relevant supplied sources" in captured_messages[-1].content


@pytest.mark.asyncio
async def test_substantive_direct_answer_uses_reasoning_model_and_full_budget(
    monkeypatch,
) -> None:
    reasoning_llm = MagicMock()
    captured = {}

    async def fake_markdown(llm, messages, **kwargs):
        captured["llm"] = llm
        captured["messages"] = messages
        captured["max_tokens"] = kwargs["max_tokens"]
        return "Detailed general answer"

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    result = await make_direct_response_node(reasoning_llm)(
        {
            "original_question": "Explain MoE in detail",
            "intent": "knowledge_query",
            "answer_detail": "detailed",
        }
    )

    assert result["draft_answer"] == "Detailed general answer"
    assert captured["llm"] is reasoning_llm
    assert captured["max_tokens"] == settings.max_answer_tokens
    assert "ANSWER DEPTH: Detailed" in captured["messages"][0].content


@pytest.mark.asyncio
async def test_standalone_question_is_classified_without_llm() -> None:
    llm = MagicMock()
    result = await make_prepare_question_node(llm)({
        "original_question": "请简要介绍 DeepSeek V4 相较其他模型的性能水平",
        "messages": [],
    })

    assert result["intent"] == "comparison"
    assert result["standalone_question"] == "请简要介绍 DeepSeek V4 相较其他模型的性能水平"
    assert result["needs_fresh_information"] is False
    assert result["requires_document_retrieval"] is False
    assert result["knowledge_policy"] == "model_primary"
    assert result["trace"][0]["strategy"] == "local"
    llm.with_structured_output.assert_not_called()


@pytest.mark.asyncio
async def test_comparison_planner_uses_history_and_document_catalog(monkeypatch) -> None:
    llm = MagicMock()
    captured_messages = []

    async def fake_structured(_llm, schema, messages, **_kwargs):
        captured_messages.extend(messages)
        assert schema is DocumentQueryPlan
        return DocumentQueryPlan(queries=[
            "DEVELOPMENT_TECHNICAL_SPEC.md backend implementation",
            "Agentic_RAG.md backend implementation",
            "backend architecture tradeoffs comparison",
        ]), {}

    monkeypatch.setattr(agent_nodes, "structured_output_with_retry", fake_structured)
    result = await make_plan_document_queries_node(llm)({
        "standalone_question": "比较两个项目的后端实现优缺点",
        "intent": "comparison",
        "messages": [],
        "available_document_names": [
            "DEVELOPMENT_TECHNICAL_SPEC.md", "Agentic_RAG.md",
        ],
    })

    assert result["document_queries"] == [
        "DEVELOPMENT_TECHNICAL_SPEC.md backend implementation",
        "Agentic_RAG.md backend implementation",
        "backend architecture tradeoffs comparison",
    ]
    assert result["trace"][0]["strategy"] == "comparison_planner"
    assert "DEVELOPMENT_TECHNICAL_SPEC.md" in captured_messages[-1].content


@pytest.mark.asyncio
async def test_web_query_planner_preserves_explicit_current_topic(monkeypatch) -> None:
    captured_messages = []

    async def fake_structured(_llm, schema, messages, **_kwargs):
        captured_messages.extend(messages)
        assert schema is WebQueryPlan
        return WebQueryPlan(queries=["Transformer self attention overview"]), {}

    monkeypatch.setattr(agent_nodes, "structured_output_with_retry", fake_structured)
    result = await make_plan_web_queries_node(MagicMock())({
        "original_question": "Please search the web for supplementary information about CNN.",
        "standalone_question": "Explain Transformer attention.",
        "intent": "knowledge_query",
        "needs_fresh_information": True,
    })

    assert result["web_queries"] == ["cnn technical overview architecture applications"]
    assert result["trace"][0]["anchored"] is True
    assert "supplementary information about CNN" in captured_messages[-1].content


@pytest.mark.asyncio
async def test_provider_stage_timeout_cancels_slow_model(monkeypatch) -> None:
    runnable = MagicMock()

    async def never_returns(_messages):
        await asyncio.Event().wait()

    runnable.ainvoke = never_returns
    monkeypatch.setattr(settings, "deepseek_stage_timeout_seconds", 0.01)

    with pytest.raises(TimeoutError):
        await _invoke_with_stage_timeout(runnable, [])


@pytest.mark.asyncio
async def test_citation_validation_rejects_non_verbatim_quote_without_llm() -> None:
    llm = MagicMock()
    node = make_validate_citations_node(llm)
    result = await node({
        "draft_answer": "Answer【S1】",
        "relevant_evidence": [{"content": "the exact source", "source_type": "document"}],
        "citations": [{"source_id": "S1", "quote": "invented quote"}],
    })

    assert result["citation_valid"] is False
    llm.with_structured_output.assert_not_called()


@pytest.mark.asyncio
async def test_citation_validation_accepts_exact_quote_without_llm() -> None:
    llm = MagicMock()
    node = make_validate_citations_node(llm)
    result = await node({
        "draft_answer": "Answer【S1】",
        "relevant_evidence": [{"content": "the exact source", "source_type": "document"}],
        "citations": [{"source_id": "S1", "quote": "the exact source"}],
    })

    assert result["citation_valid"] is True
    llm.with_structured_output.assert_not_called()


@pytest.mark.asyncio
async def test_ascii_inline_citation_is_mapped_and_validated_locally() -> None:
    source = "The exact source text for the answer."
    state = {
        "draft_answer": "Supported answer [S1]",
        "relevant_evidence": [{"content": source, "source_type": "document"}],
    }

    state.update(await make_extract_citations_node()(state))
    validation = await make_validate_citations_node(MagicMock())(state)

    assert state["citations"][0]["source_id"] == "S1"
    assert state["citations"][0]["quote"] == source
    assert validation["citation_valid"] is True
    assert route_after_validate(validation) == "persist_result"


@pytest.mark.asyncio
async def test_decorated_and_grouped_inline_citations_remain_grounded() -> None:
    state = {
        "draft_answer": (
            "The local model can pre-filter evidence【S1 中的 `grade_document_evidence`】. "
            "The workflow keeps source metadata local【S1、S2】."
        ),
        "relevant_evidence": [
            {"content": "The first trusted source.", "source_type": "document"},
            {"content": "The second trusted source.", "source_type": "document"},
        ],
        "knowledge_policy": "strict_sources",
    }

    state.update(await make_extract_citations_node()(state))
    validation = await make_validate_citations_node(MagicMock())(state)

    assert [citation["source_id"] for citation in state["citations"]] == ["S1", "S2"]
    assert validation["citation_valid"] is True
    assert route_after_validate({**state, **validation}) == "persist_result"


@pytest.mark.asyncio
async def test_out_of_range_citation_remains_a_strict_source_failure() -> None:
    state = {
        "draft_answer": "Unsupported claim【S99】",
        "relevant_evidence": [{"content": "The only source.", "source_type": "document"}],
        "knowledge_policy": "strict_sources",
    }
    state.update(await make_extract_citations_node()(state))

    validation = await make_validate_citations_node(MagicMock())(state)

    assert validation["citation_valid"] is False


@pytest.mark.asyncio
async def test_citation_validation_allows_general_answer_without_source_claims() -> None:
    result = await make_validate_citations_node(MagicMock())({
        "draft_answer": "Here is a general framework for comparing the two designs.",
        "relevant_evidence": [{"content": "document text", "source_type": "document"}],
        "citations": [],
    })

    assert result["citation_valid"] is True


@pytest.mark.asyncio
async def test_insufficient_evidence_uses_helpful_general_assistant(monkeypatch) -> None:
    async def fake_markdown(*_args, **_kwargs):
        return "I can explain a general way to compare the two backend designs."

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    result = await make_insufficient_response_node(MagicMock())({
        "original_question": "Compare the two designs.",
        "messages": [],
    })

    assert result["draft_answer"].startswith("I can explain")
    assert result["citations"] == []
    assert result["trace"][0]["strategy"] == "general_assistant"


@pytest.mark.asyncio
async def test_inline_citation_preserves_whitespace_in_trusted_quote(monkeypatch) -> None:
    async def fake_markdown(*_args, **_kwargs):
        return "DeepSeek supports tool calls.【S1】"

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    node = make_generate_answer_node(MagicMock(), TokenBudget())
    result = await node({
        "standalone_question": "What does DeepSeek support?",
        "relevant_evidence": [{
            "content": "DeepSeek supports tool calls\n  and JSON output.",
            "source_type": "document",
        }],
    })
    result.update(await make_extract_citations_node()(result))

    validation = await make_validate_citations_node(MagicMock())(result)

    assert result["citations"][0]["quote"] == (
        "DeepSeek supports tool calls\n  and JSON output."
    )
    assert validation["citation_valid"] is True
    assert route_after_validate(validation) == "persist_result"


@pytest.mark.asyncio
async def test_inline_citation_preserves_pdf_line_wrap_hyphens(monkeypatch) -> None:
    source = (
        "DeepSeek-V4-Flash-Max exhibits lower per-\nformance in knowledge evaluations. "
        "It achieves comparable results with a larger thinking bud-\nget."
    )

    async def fake_markdown(*_args, **_kwargs):
        return "Supported comparison【S1】"

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    result = await make_generate_answer_node(MagicMock(), TokenBudget())({
        "standalone_question": "Compare the model",
        "relevant_evidence": [{"content": source, "source_type": "document"}],
    })
    result.update(await make_extract_citations_node()(result))

    assert result["citations"][0]["quote"] == source
    validation = await make_validate_citations_node(MagicMock())(result)
    assert validation["citation_valid"] is True


@pytest.mark.asyncio
async def test_inline_citation_maps_to_complete_trusted_source(monkeypatch) -> None:
    source = "The source contains the complete benchmark comparison and methodology."

    async def fake_markdown(*_args, **_kwargs):
        return "Supported answer【S1】"

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    result = await make_generate_answer_node(MagicMock(), TokenBudget())({
        "standalone_question": "What does the benchmark show?",
        "relevant_evidence": [{"content": source, "source_type": "document"}],
    })
    result.update(await make_extract_citations_node()(result))

    assert result["citations"][0]["quote"] == source
    validation = await make_validate_citations_node(MagicMock())(result)
    assert validation["citation_valid"] is True


@pytest.mark.asyncio
async def test_strict_source_invalid_citations_fail_without_rewriting_answer() -> None:
    node = make_repair_answer_node(MagicMock())
    result = await node({
        "standalone_question": "Question",
        "draft_answer": "Old answer",
        "citation_valid": False,
        "relevant_evidence": [{"content": "the exact source", "source_type": "document"}],
        "citations": [{"source_id": "S1", "quote": "bad"}],
        "knowledge_policy": "strict_sources",
    })

    assert result["citation_valid"] is False
    assert result["failure_reason"] == "Strict-source citation validation failed."
    assert "draft_answer" not in result


def test_fallback_freshness_routes_directly_to_web_search() -> None:
    assert route_after_grade({
        "retrieval_mode": "fallback",
        "evidence_sufficient": True,
        "needs_fresh_information": True,
        "document_retrieval_round": 1,
        "rewrite_count": 0,
    }) == "decide_web_search"


@pytest.mark.asyncio
async def test_transient_llm_errors_are_retried(monkeypatch) -> None:
    runnable = MagicMock()
    runnable.ainvoke = AsyncMock(side_effect=[
        httpx.ReadTimeout("timeout"),
        httpx.ConnectError("connect failed"),
        "ok",
    ])
    monkeypatch.setattr("app.llm.retry.asyncio.sleep", AsyncMock())

    result = await ainvoke_with_transient_retry(runnable, "input", max_retries=2)

    assert result == "ok"
    assert runnable.ainvoke.await_count == 3


def test_web_cache_key_includes_result_limit() -> None:
    assert _normalize_query("tavily", " Same   Query ", 5) != _normalize_query(
        "tavily", "same query", 8
    )


@pytest.mark.asyncio
async def test_web_cache_upsert_is_concurrency_safe(
    monkeypatch,
    medium_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    monkeypatch.setattr(web_search_module, "async_session", medium_db_factory)
    service = WebSearchService(
        provider=MagicMock(), fetcher=MagicMock(), normalizer=MagicMock()
    )
    first = [WebSearchResult(title="first", url="https://example.com/1", snippet="one")]
    second = [WebSearchResult(title="second", url="https://example.com/2", snippet="two")]

    await asyncio.gather(
        service._set_cache("partition", "tavily", "hash", first),
        service._set_cache("partition", "tavily", "hash", second),
    )

    async with medium_db_factory() as db:
        rows = list((await db.scalars(select(WebSearchCache))).all())
    assert len(rows) == 1
    assert rows[0].results_json["results"][0]["title"] in {"first", "second"}


@pytest.mark.asyncio
async def test_conversation_and_message_cursors_follow_sort_order(
    medium_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    timestamp = datetime.now(UTC)
    scope = PartitionScope("user-1", "partition-1", "viewer")
    async with medium_db_factory() as db:
        conversations = [
            Conversation(
                id=conversation_id,
                partition_id=scope.partition_id,
                created_by=scope.user_id,
                title=conversation_id,
                retrieval_mode="documents",
                created_at=timestamp,
                updated_at=timestamp,
            )
            for conversation_id in ("conv-a", "conv-b", "conv-c")
        ]
        db.add_all(conversations)
        await db.flush()
        db.add_all([
            Message(
                id=message_id,
                partition_id=scope.partition_id,
                conversation_id="conv-a",
                author_user_id=scope.user_id,
                role="user",
                content=message_id,
                created_at=timestamp,
            )
            for message_id in ("msg-a", "msg-b", "msg-c")
        ])
        await db.commit()

    async with medium_db_factory() as db:
        service = ConversationService(db)
        first_page, _ = await service.list(scope, limit=1)
        second_page, _ = await service.list(scope, cursor=first_page[-1]["id"], limit=1)
        first_messages = await service.get_messages(scope, "conv-a", limit=2)
        second_messages = await service.get_messages(
            scope, "conv-a", cursor=first_messages[-1]["id"], limit=2
        )

    assert [item["id"] for item in first_page] == ["conv-c"]
    assert [item["id"] for item in second_page] == ["conv-b"]
    assert [item["id"] for item in first_messages] == ["msg-a", "msg-b"]
    assert [item["id"] for item in second_messages] == ["msg-c"]


@pytest.mark.asyncio
async def test_conversation_delete_rejects_running_agent_run(
    medium_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    scope = PartitionScope("user-1", "partition-1", "viewer")
    async with medium_db_factory() as db:
        db.add(Conversation(
            id="conv-delete",
            partition_id=scope.partition_id,
            created_by=scope.user_id,
            title="Keep while running",
            retrieval_mode="documents",
        ))
        db.add(Message(
            id="msg-delete",
            partition_id=scope.partition_id,
            conversation_id="conv-delete",
            author_user_id=scope.user_id,
            role="user",
            content="still running",
        ))
        db.add(AgentRun(
            id="run-delete",
            partition_id=scope.partition_id,
            conversation_id="conv-delete",
            requested_by=scope.user_id,
            client_request_id="request-delete",
            user_message_id="msg-delete",
            knowledge_base_ids_json=[],
            retrieval_mode="documents",
            status="running",
        ))
        await db.commit()

    async with medium_db_factory() as db:
        service = ConversationService(db)
        with pytest.raises(RunInProgressError):
            await service.delete(scope, "conv-delete")

    async with medium_db_factory() as db:
        assert await db.get(Conversation, "conv-delete") is not None


@pytest.mark.asyncio
async def test_conversation_delete_respects_production_foreign_keys(tmp_path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'delete-fk.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def enable_foreign_keys(dbapi_connection, _connection_record) -> None:
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        scope = PartitionScope("user-delete", "partition-delete", "owner")
        async with factory() as db:
            db.add(User(
                id=scope.user_id,
                username="delete-owner",
                display_name="Delete Owner",
                password_hash="unused",
            ))
            await db.commit()
            db.add(Partition(
                id=scope.partition_id,
                name="Delete Partition",
                slug="delete-partition",
                created_by=scope.user_id,
            ))
            await db.commit()
            db.add(Conversation(
                id="conv-completed",
                partition_id=scope.partition_id,
                created_by=scope.user_id,
                title="Completed conversation",
                retrieval_mode="documents",
            ))
            await db.commit()
            db.add(Message(
                id="msg-completed",
                partition_id=scope.partition_id,
                conversation_id="conv-completed",
                author_user_id=scope.user_id,
                role="user",
                content="finished",
            ))
            await db.commit()
            db.add(AgentRun(
                id="run-completed",
                partition_id=scope.partition_id,
                conversation_id="conv-completed",
                requested_by=scope.user_id,
                client_request_id="request-completed",
                user_message_id="msg-completed",
                knowledge_base_ids_json=[],
                retrieval_mode="documents",
                status="completed",
            ))
            await db.commit()

        async with factory() as db:
            run_ids = await ConversationService(db).delete(scope, "conv-completed")
            await db.commit()
            assert run_ids == ["run-completed"]
            assert await db.get(Conversation, "conv-completed") is None
            assert await db.get(Message, "msg-completed") is None
            assert await db.get(AgentRun, "run-completed") is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_user_lookup_rejects_non_admin_without_owned_partition(
    medium_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    current_user = CurrentUser("user-1", "viewer", "Viewer", False)
    async with medium_db_factory() as db:
        with pytest.raises(ForbiddenError):
            await lookup_users(query="ad", current_user=current_user, db=db)


@pytest.mark.asyncio
async def test_upload_commits_document_and_durable_ingestion_job_together(
    monkeypatch,
    tmp_path,
    medium_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    scope = PartitionScope("user-1", "partition-1", "owner")
    kb_id = "kb-upload"
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    async with medium_db_factory() as db:
        db.add(KnowledgeBase(
            id=kb_id,
            partition_id=scope.partition_id,
            name="Upload KB",
            embedding_model="BAAI/bge-m3",
            embedding_dimension=1024,
            created_by=scope.user_id,
        ))
        await db.commit()

    upload = UploadFile(
        BytesIO(b"plain text document"),
        size=19,
        filename="document.txt",
        headers=Headers({"content-type": "text/plain"}),
    )
    background_tasks = BackgroundTasks()
    async with medium_db_factory() as db:
        result = await DocumentService.upload(
            db, scope, kb_id, upload, background_tasks
        )

    async with medium_db_factory() as db:
        persisted = await db.get(Document, result["id"])
        job = await db.scalar(
            select(BackgroundJob).where(
                BackgroundJob.job_type == "document_ingest",
                BackgroundJob.target_id == result["id"],
            )
        )
    assert persisted is not None
    assert persisted.status == "pending"
    assert job is not None
    assert job.status == "queued"
    assert len(background_tasks.tasks) == 0


@pytest.mark.asyncio
async def test_upload_integrity_conflict_rolls_back_and_removes_file(
    monkeypatch,
    tmp_path,
    medium_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    scope = PartitionScope("user-1", "partition-1", "owner")
    kb_id = "kb-upload-conflict"
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(document_module, "_new_id", lambda: "doc-upload-conflict")
    async with medium_db_factory() as db:
        db.add(
            KnowledgeBase(
                id=kb_id,
                partition_id=scope.partition_id,
                name="Upload KB",
                embedding_model="BAAI/bge-m3",
                embedding_dimension=1024,
                created_by=scope.user_id,
            )
        )
        await db.commit()

    upload = UploadFile(
        BytesIO(b"plain text document"),
        size=19,
        filename="document.txt",
        headers=Headers({"content-type": "text/plain"}),
    )
    async with medium_db_factory() as db:
        monkeypatch.setattr(
            db,
            "flush",
            AsyncMock(
                side_effect=IntegrityError("INSERT", {}, Exception("unique"))
            ),
        )
        with pytest.raises(DuplicateDocumentError):
            await DocumentService.upload(db, scope, kb_id, upload, BackgroundTasks())
        assert db.in_transaction() is False

    storage_dir = (
        tmp_path / "files" / scope.partition_id / kb_id / "doc-upload-conflict"
    )
    assert storage_dir.exists() is False


@pytest.mark.asyncio
async def test_upload_queue_failure_rolls_back_and_removes_file(
    monkeypatch,
    tmp_path,
    medium_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    scope = PartitionScope("user-1", "partition-1", "owner")
    kb_id = "kb-upload-queue-failure"
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(document_module, "_new_id", lambda: "doc-upload-queue-failure")
    monkeypatch.setattr(
        document_module,
        "enqueue_job",
        AsyncMock(side_effect=RuntimeError("queue failed")),
    )
    async with medium_db_factory() as db:
        db.add(
            KnowledgeBase(
                id=kb_id,
                partition_id=scope.partition_id,
                name="Upload KB",
                embedding_model="BAAI/bge-m3",
                embedding_dimension=1024,
                created_by=scope.user_id,
            )
        )
        await db.commit()

    upload = UploadFile(
        BytesIO(b"plain text document"),
        size=19,
        filename="document.txt",
        headers=Headers({"content-type": "text/plain"}),
    )
    async with medium_db_factory() as db:
        with pytest.raises(RuntimeError, match="queue failed"):
            await DocumentService.upload(db, scope, kb_id, upload, BackgroundTasks())
        assert db.in_transaction() is False

    storage_dir = (
        tmp_path
        / "files"
        / scope.partition_id
        / kb_id
        / "doc-upload-queue-failure"
    )
    assert storage_dir.exists() is False


@pytest.mark.asyncio
async def test_delete_quarantines_document_and_releases_content_hash(
    medium_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    scope = PartitionScope("user-1", "partition-1", "owner")
    original_sha = "a" * 64
    async with medium_db_factory() as db:
        db.add(KnowledgeBase(
            id="kb-delete-job",
            partition_id=scope.partition_id,
            name="Delete Job KB",
            embedding_model="BAAI/bge-m3",
            embedding_dimension=1024,
            created_by=scope.user_id,
        ))
        db.add(Document(
            id="doc-delete-job",
            partition_id=scope.partition_id,
            knowledge_base_id="kb-delete-job",
            uploaded_by=scope.user_id,
            original_name="same.txt",
            stored_path="partition-1/kb-delete-job/doc-delete-job/same.txt",
            mime_type="text/plain",
            size_bytes=4,
            sha256=original_sha,
            status="ready",
        ))
        await db.commit()

    background_tasks = BackgroundTasks()
    async with medium_db_factory() as db:
        await DocumentService.delete(
            db,
            scope,
            "doc-delete-job",
            background_tasks,
        )

    async with medium_db_factory() as db:
        deleting = await db.get(Document, "doc-delete-job")
        cleanup_job = await db.scalar(
            select(BackgroundJob).where(
                BackgroundJob.job_type == "document_delete",
                BackgroundJob.target_id == "doc-delete-job",
            )
        )
        visible = await DocumentService.list(db, scope, kb_id="kb-delete-job")
        deleting_filter = await DocumentService.list(
            db,
            scope,
            kb_id="kb-delete-job",
            status="deleting",
        )
        db.add(Document(
            id="doc-reupload",
            partition_id=scope.partition_id,
            knowledge_base_id="kb-delete-job",
            uploaded_by=scope.user_id,
            original_name="same.txt",
            stored_path="partition-1/kb-delete-job/doc-reupload/same.txt",
            mime_type="text/plain",
            size_bytes=4,
            sha256=original_sha,
            status="pending",
        ))
        await db.flush()

    assert deleting is not None
    assert deleting.status == "deleting"
    assert deleting.sha256 != original_sha
    assert cleanup_job is not None
    assert cleanup_job.payload_json["knowledge_base_id"] == "kb-delete-job"
    assert visible == []
    assert [item["id"] for item in deleting_filter] == ["doc-delete-job"]
    assert len(background_tasks.tasks) == 0


@pytest.mark.asyncio
async def test_indexer_closes_only_owned_qdrant_client() -> None:
    owned_client = AsyncMock()
    owned = Indexer()
    owned._qdrant = owned_client
    await owned.close()
    owned_client.close.assert_awaited_once()

    external_client = AsyncMock()
    external = Indexer(qdrant_client=external_client)
    await external.close()
    external_client.close.assert_not_awaited()


def test_cjk_tokenizer_emits_unigrams_and_bigrams() -> None:
    assert tokenize("中文文档") == ["中", "文", "文", "档", "中文", "文文", "文档"]
    assert set(tokenize("中文")) <= set(tokenize("中文文档"))


@pytest.mark.asyncio
async def test_fts_updates_one_document_preserves_scope_and_rejects_match_syntax(tmp_path):
    index = FTSIndex(tmp_path / "search.sqlite3")
    index.upsert_document("p", "kb", "doc-1", [
        {"chunk_id": "one", "document_id": "doc-1", "content": "中文文档 timeout"},
    ])
    index.upsert_document("p", "kb", "doc-2", [
        {"chunk_id": "two", "document_id": "doc-2", "content": "beta"},
    ])
    index.upsert_document("other", "kb", "doc-1", [
        {"chunk_id": "outside", "document_id": "doc-1", "content": "中文文档 timeout"},
    ])
    retriever = SparseRetriever(index)
    actual = await retriever.retrieve(['"文档" timeout:*'], "p", ["kb"])
    assert [hit.id for hit in actual] == ["one"]
    assert await retriever.retrieve(["文档"], "p", ["kb"], document_ids=["doc-2"]) == []

    index.upsert_document("p", "kb", "doc-1", [
        {"chunk_id": "one-new", "document_id": "doc-1", "content": "重试 retry"},
    ])
    assert await retriever.retrieve(["timeout"], "p", ["kb"]) == []
    assert [hit.id for hit in await retriever.retrieve(["retry"], "p", ["kb"])] == ["one-new"]
    assert index.count("p", "kb") == 2
    index.delete_document("p", "kb", "doc-2")
    assert index.count("p", "kb") == index.count("other", "kb") == 1


@pytest.mark.asyncio
async def test_hybrid_skips_same_dimension_kb_using_a_different_model(
    monkeypatch, medium_db_factory,
):
    monkeypatch.setattr(settings, "embedding_model", "Qwen/Qwen3-Embedding-0.6B")
    monkeypatch.setattr(settings, "embedding_dimension", 1024)
    async with medium_db_factory() as db:
        db.add(Partition(id="p", name="P", slug="p", status="active", created_by="u"))
        db.add(KnowledgeBase(
            id="kb", partition_id="p", name="legacy", created_by="u",
            embedding_model="BAAI/bge-m3", embedding_dimension=1024,
        ))
        db.add(Document(
            id="doc", partition_id="p", knowledge_base_id="kb", uploaded_by="u",
            original_name="d.txt", stored_path="d.txt",
            mime_type="text/plain", size_bytes=2, sha256="sha", status="ready",
        ))
        await db.commit()
    dense, sparse = MagicMock(), MagicMock()
    dense.retrieve = AsyncMock(return_value=[])
    sparse.retrieve = AsyncMock(return_value=[])
    hybrid = HybridRetriever(
        dense_retriever=dense, sparse_retriever=sparse, session_factory=medium_db_factory,
    )
    assert await hybrid.retrieve(["query"], "p", ["kb"]) == []
    dense.retrieve.assert_not_called()
    sparse.retrieve.assert_awaited_once()


@pytest.mark.asyncio
async def test_knowledge_base_deletion_cleans_indexes_files_and_database(
    monkeypatch,
    tmp_path,
    medium_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    partition_id = "partition-1"
    kb_id = "kb-1"
    async with medium_db_factory() as db:
        db.add(KnowledgeBase(
            id=kb_id,
            partition_id=partition_id,
            name="KB",
            embedding_model="BAAI/bge-m3",
            embedding_dimension=1024,
            created_by="user-1",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        ))
        await db.commit()

    kb_directory = tmp_path / "files" / partition_id / kb_id
    kb_directory.mkdir(parents=True)
    (kb_directory / "document.txt").write_text("content", encoding="utf-8")
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(ingestion_module, "async_session", medium_db_factory)

    fake_indexer = MagicMock()
    fake_indexer.delete_knowledge_base_points = AsyncMock(return_value=1)
    fake_indexer.close = AsyncMock()
    monkeypatch.setattr(indexer_module, "Indexer", MagicMock(return_value=fake_indexer))

    await ingestion_module.IngestionService.delete_knowledge_base(partition_id, kb_id)

    assert not kb_directory.exists()
    fake_indexer.delete_knowledge_base_points.assert_awaited_once_with(partition_id, kb_id)
    fake_indexer.close.assert_awaited_once()
    async with medium_db_factory() as db:
        assert await db.get(KnowledgeBase, kb_id) is None
