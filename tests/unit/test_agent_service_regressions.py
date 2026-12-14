"""Regression tests for agent idempotency, ownership, and cancellation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessageChunk
from langgraph.graph import END, START, StateGraph
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

import app.agent.service as agent_service_module
from app.agent.nodes import make_direct_response_node, make_persist_result_node
from app.agent.service import AgentService
from app.agent.state import RAGState
from app.agent.supplement_state import SupplementStateService
from app.api.deps import PartitionScope, get_current_user, get_partition_scope
from app.api.v1 import chat as chat_api
from app.core.config import settings
from app.core.conversation_title import DEFAULT_CONVERSATION_TITLE
from app.core.errors import AgentExecutionError, PartitionNotFoundError, RunNotRetryableError
from app.core.security import compute_token_digest
from app.db.base import Base
from app.db.models.agent_run import AgentRun
from app.db.models.auth_session import AuthSession
from app.db.models.conversation import Conversation
from app.db.models.document import Document
from app.db.models.knowledge_base import KnowledgeBase
from app.db.models.message import Message
from app.db.models.user import User
from app.db.session import get_db
from app.llm.streaming import publish_answer_chunk
from app.verification.policy import legacy_egress


@pytest.mark.parametrize(
    ("metrics", "expected"),
    [
        (
            {
                "web_search_performed": True,
                "kept_web": 2,
                "kept_official": 1,
                "official_requirement_met": True,
                "relevant": 3,
            },
            "采用 2 条网络证据，其中 1 条官方来源",
        ),
        (
            {
                "web_search_performed": True,
                "kept_web": 1,
                "kept_official": 0,
                "official_requirement_met": False,
                "relevant": 2,
            },
            "已完成网络检索，但未找到符合要求的官方来源",
        ),
        (
            {
                "web_search_performed": True,
                "kept_web": 0,
                "kept_official": 0,
                "official_requirement_met": True,
                "relevant": 1,
            },
            "已完成网络检索，但没有网页通过相关性与质量门槛",
        ),
    ],
)
def test_public_merge_progress_distinguishes_web_adoption_outcomes(
    metrics: dict,
    expected: str,
) -> None:
    event = agent_service_module._public_progress_event(
        "run-1",
        {"node": "grade_and_merge_evidence", "duration_ms": 120, **metrics},
    )

    assert event["detail"] == expected


@pytest.mark.parametrize(
    ("result", "expected_label", "expected_detail"),
    [
        ("failure", "网络检索失败", "网络来源暂时不可用，本次请求未采用网络证据"),
        ("skipped", "网络检索不可用", "当前未启用网络检索，本次请求未采用网络证据"),
    ],
)
def test_public_web_progress_does_not_report_failure_as_completed(
    result: str,
    expected_label: str,
    expected_detail: str,
) -> None:
    event = agent_service_module._public_progress_event(
        "run-1",
        {"node": "web_search", "duration_ms": 120, "result": result},
    )

    assert event["label"] == expected_label
    assert event["detail"] == expected_detail


def test_stage_a_trace_exposes_bounded_web_counts_without_evidence_text() -> None:
    trace = agent_service_module._sanitize_trace([
        {
            "node": "grade_and_merge_evidence",
            "duration_ms": 12,
            "total_doc": 3,
            "total_web": 7,
            "kept_doc": 2,
            "kept_web": 2,
            "kept_official": 1,
            "web_search_performed": True,
            "official_requirement_met": True,
            "freshness_covered": True,
            "content": "must not leave the graph",
        }
    ])

    assert trace[0]["kept_web"] == 2
    assert trace[0]["kept_official"] == 1
    assert "content" not in trace[0]


@pytest.fixture
async def agent_db_factory(tmp_path) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'agent-service.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


async def _create_conversation(
    factory: async_sessionmaker[AsyncSession],
    *,
    partition_id: str = "partition-1",
    user_id: str = "user-1",
    title: str = "Test conversation",
    title_pending: bool = False,
) -> Conversation:
    async with factory() as db:
        conversation = Conversation(
            partition_id=partition_id,
            created_by=user_id,
            title=title,
            title_pending=title_pending,
            retrieval_mode="documents",
        )
        db.add(conversation)
        await db.commit()
        return conversation


async def _create_existing_run(
    factory: async_sessionmaker[AsyncSession],
    conversation: Conversation,
    *,
    status: str,
    client_request_id: str,
) -> AgentRun:
    async with factory() as db:
        message = Message(
            partition_id=conversation.partition_id,
            conversation_id=conversation.id,
            author_user_id=conversation.created_by,
            role="user",
            content="Question",
            citations_json=[],
        )
        db.add(message)
        await db.flush()
        run = AgentRun(
            partition_id=conversation.partition_id,
            conversation_id=conversation.id,
            requested_by=conversation.created_by,
            client_request_id=client_request_id,
            user_message_id=message.id,
            knowledge_base_ids_json=["kb-1"],
            retrieval_mode="documents",
            status=status,
        )
        db.add(run)
        await db.commit()
        return run


async def _create_pending_supplement(
    factory: async_sessionmaker[AsyncSession],
    conversation: Conversation,
) -> tuple[AgentRun, Message, dict]:
    """Create the persisted source-of-truth pair used by stage B."""
    async with factory() as db:
        user_message = Message(
            partition_id=conversation.partition_id,
            conversation_id=conversation.id,
            author_user_id=conversation.created_by,
            role="user",
            content="解释 DSAP 论文，并在证据不足时请求补充许可。",
            citations_json=[],
        )
        db.add(user_message)
        await db.flush()
        source_run = AgentRun(
            partition_id=conversation.partition_id,
            conversation_id=conversation.id,
            requested_by=conversation.created_by,
            client_request_id="10101010-1010-4010-8010-101010101010",
            user_message_id=user_message.id,
            knowledge_base_ids_json=["kb-1"],
            retrieval_mode="fallback",
            status="completed",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
        )
        db.add(source_run)
        await db.flush()
        pending = {
            "status": "required",
            "source_run_id": source_run.id,
            "original_question": user_message.content,
            "target_document_names": ["DSAP_AAAI2026.pdf"],
        }
        trace = {"steps": [], "supplement": pending}
        assistant = Message(
            partition_id=conversation.partition_id,
            conversation_id=conversation.id,
            author_user_id=None,
            role="assistant",
            content="是否允许补充模型知识？",
            citations_json=[],
            trace_json=trace,
        )
        db.add(assistant)
        await db.flush()
        source_run.assistant_message_id = assistant.id
        source_run.trace_json = trace
        await db.commit()
        return source_run, assistant, pending


class _CaptureAndPersistGraph:
    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        *,
        fail: bool = False,
    ) -> None:
        self.state: dict | None = None
        self._persist = make_persist_result_node(factory)
        self._fail = fail

    async def ainvoke(self, state: dict, _config: dict) -> dict:
        self.state = state
        final_state = state | {
            "draft_answer": "模型知识补充（非文档证据）\n\n补充回答",
            "citations": [],
            "trace": [],
            "failure_reason": "provider failed" if self._fail else None,
        }
        await self._persist(final_state)
        return final_state


class _NeverGraph:
    async def ainvoke(self, _state: dict, _config: dict) -> dict:
        raise AssertionError("Graph must not run")


class _BlockingGraph:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def ainvoke(self, _state: dict, _config: dict) -> dict:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


class _CaptureInitialStateGraph:
    def __init__(self) -> None:
        self.state: dict | None = None

    async def ainvoke(self, state: dict, _config: dict) -> dict:
        self.state = state
        return state | {
            "draft_answer": "Transformed answer",
            "citations": [],
            "trace": [],
            "failure_reason": None,
        }


@pytest.mark.asyncio
async def test_context_snapshot_never_walks_back_past_the_latest_assistant_answer(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A new topic must not inherit a much older document's evidence."""
    conversation = await _create_conversation(agent_db_factory)
    old_run = await _create_existing_run(
        agent_db_factory,
        conversation,
        status="completed",
        client_request_id="80808080-8080-4080-8080-808080808080",
    )
    latest_run = await _create_existing_run(
        agent_db_factory,
        conversation,
        status="completed",
        client_request_id="81818181-8181-4181-8181-818181818181",
    )
    async with agent_db_factory() as db:
        old_answer = Message(
            partition_id=conversation.partition_id,
            conversation_id=conversation.id,
            author_user_id=None,
            role="assistant",
            content="Older answer about document A",
            citations_json=[],
        )
        latest_answer = Message(
            partition_id=conversation.partition_id,
            conversation_id=conversation.id,
            author_user_id=None,
            role="assistant",
            content="Latest answer about an unrelated topic",
            citations_json=[],
        )
        db.add_all([old_answer, latest_answer])
        await db.flush()
        latest_answer.created_at = old_answer.created_at + timedelta(seconds=1)
        persisted_old = await db.get(AgentRun, old_run.id)
        persisted_latest = await db.get(AgentRun, latest_run.id)
        assert persisted_old is not None and persisted_latest is not None
        persisted_old.assistant_message_id = old_answer.id
        persisted_old.trace_json = {
            "document_evidence_snapshot": {"version": 1, "items": [{
                "evidence_id": "document:doc-a:chunk:one",
                "source_type": "document",
                "document_id": "doc-a",
                "chunk_id": "one",
                "content": "Old document A fact",
            }]},
        }
        persisted_latest.assistant_message_id = latest_answer.id
        persisted_latest.trace_json = {"steps": []}
        await db.commit()

        snapshot = await AgentService(_NeverGraph(), agent_db_factory)._load_context_snapshot(
            db, conversation.partition_id, conversation.id
        )

    assert snapshot["answer"] == "Latest answer about an unrelated topic"
    assert snapshot["document_evidence_snapshot"] is None


@pytest.mark.asyncio
async def test_explicit_revalidation_carries_the_last_cited_document_snapshot(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    previous = await _create_existing_run(
        agent_db_factory,
        conversation,
        status="completed",
        client_request_id="81818181-8181-4818-8818-818181818181",
    )
    snapshot = {
        "version": 1,
        "items": [{
            "evidence_id": "document:doc-dsap:chunk:chunk-17",
            "source_type": "document",
            "document_id": "doc-dsap",
            "chunk_id": "chunk-17",
            "title": "DSAP_AAAI2026.pdf",
            "page": 8,
            "section": "Ablation",
            "content": "The previous answer cited this ablation result.",
        }],
    }
    async with agent_db_factory() as db:
        db.add(KnowledgeBase(
            id="kb-1",
            partition_id=conversation.partition_id,
            name="Snapshot KB",
            embedding_model="BAAI/bge-m3",
            embedding_dimension=1024,
            created_by=conversation.created_by,
        ))
        db.add(Document(
            id="doc-dsap",
            partition_id=conversation.partition_id,
            knowledge_base_id="kb-1",
            uploaded_by=conversation.created_by,
            original_name="DSAP_AAAI2026.pdf",
            stored_path="partition-1/kb-1/dsap.pdf",
            mime_type="application/pdf",
            size_bytes=1,
            sha256="d" * 64,
            status="ready",
        ))
        persisted = await db.get(AgentRun, previous.id)
        assert persisted is not None
        persisted.trace_json = {"steps": [], "document_evidence_snapshot": snapshot}
        assistant = Message(
            partition_id=conversation.partition_id,
            conversation_id=conversation.id,
            author_user_id=None,
            role="assistant",
            content="The cited DSAP answer.",
            citations_json=[],
        )
        db.add(assistant)
        await db.flush()
        persisted.assistant_message_id = assistant.id
        await db.commit()

    graph = _CaptureInitialStateGraph()
    await AgentService(graph, agent_db_factory).run(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="Revalidate the previous document conclusion before answering.",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="documents",
        client_request_id="82828282-8282-4828-8828-828282828282",
    )

    assert graph.state is not None
    assert graph.state["prior_document_evidence"] == [{
        "evidence_id": "document:doc-dsap:chunk:chunk-17",
        "content": "The previous answer cited this ablation result.",
        "source_type": "document",
        "document_id": "doc-dsap",
        "chunk_id": "chunk-17",
        "title": "DSAP_AAAI2026.pdf",
        "page": 8,
        "section": "Ablation",
        "score": 0.0,
        "source_id": "",
        "query_matches": [],
        "is_prior_snapshot": True,
    }]


@pytest.mark.asyncio
async def test_revalidation_drops_a_snapshot_for_a_document_that_is_not_ready(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    previous = await _create_existing_run(
        agent_db_factory,
        conversation,
        status="completed",
        client_request_id="84848484-8484-4848-8848-848484848484",
    )
    async with agent_db_factory() as db:
        persisted = await db.get(AgentRun, previous.id)
        assert persisted is not None
        persisted.trace_json = {
            "steps": [],
            "document_evidence_snapshot": {
                "version": 1,
                "items": [{
                    "evidence_id": "document:deleted:chunk:one",
                    "source_type": "document",
                    "document_id": "deleted",
                    "chunk_id": "one",
                    "title": "Deleted.pdf",
                    "page": 1,
                    "section": None,
                    "content": "This stale content must not be reused.",
                }],
            },
        }
        await db.commit()

    graph = _CaptureInitialStateGraph()
    await AgentService(graph, agent_db_factory).run(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="Revalidate the previous document conclusion.",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="documents",
        client_request_id="85858585-8585-4858-8858-858585858585",
    )

    assert graph.state is not None
    assert graph.state["prior_document_evidence"] == []


@pytest.mark.asyncio
async def test_persisted_result_keeps_stable_snapshot_for_cited_document_evidence(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    run = await _create_existing_run(
        agent_db_factory,
        conversation,
        status="running",
        client_request_id="83838383-8383-4838-8838-838383838383",
    )
    await make_persist_result_node(agent_db_factory)({
        "partition_id": conversation.partition_id,
        "conversation_id": conversation.id,
        "run_id": run.id,
        "draft_answer": "A cited answer.",
        "citations": [{
            "source_id": "S1",
            "source_type": "document",
            "title": "DSAP_AAAI2026.pdf",
            "quote": "The paper reports the ablation result.",
            "document_id": "doc-dsap",
            "chunk_id": "chunk-17",
            "page": 8,
        }],
        "trace": [],
        "failure_reason": None,
    })

    async with agent_db_factory() as db:
        persisted = await db.get(AgentRun, run.id)
    assert persisted is not None
    assert persisted.trace_json["document_evidence_snapshot"] == {
        "version": 1,
        "items": [{
            "evidence_id": "document:doc-dsap:chunk:chunk-17",
            "source_type": "document",
            "document_id": "doc-dsap",
            "chunk_id": "chunk-17",
            "title": "DSAP_AAAI2026.pdf",
            "page": 8,
            "section": None,
            "content": "The paper reports the ablation result.",
        }],
    }


def test_web_search_completion_announces_evidence_screening_as_the_next_active_stage() -> None:
    event = agent_service_module._active_progress_after_trace("run-1", {"node": "web_search"})

    assert event == {
        "run_id": "run-1",
        "stage": "grade_and_merge_evidence",
        "label": "正在筛选网络证据",
        "detail": "正在筛选与问题相关的网络来源",
        "state": "active",
    }


@pytest.mark.asyncio
async def test_service_supplies_the_latest_assistant_result_to_context_fast_path(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Dropping the prior-turn snapshot must make this service contract fail."""
    conversation = await _create_conversation(agent_db_factory)
    citations = [{
        "source_id": "S1",
        "source_type": "document",
        "document_id": "doc-fast",
        "title": "DSAP_AAAI2026.pdf",
        "quote": "Trusted prior evidence",
    }]
    async with agent_db_factory() as db:
        db.add(KnowledgeBase(
            id="kb-1", name="Active", partition_id=conversation.partition_id,
            embedding_dimension=1024, embedding_model="local", created_by=conversation.created_by,
        ))
        db.add(Document(
            id="doc-fast", partition_id=conversation.partition_id, knowledge_base_id="kb-1",
            uploaded_by=conversation.created_by, original_name="DSAP_AAAI2026.pdf",
            stored_path="doc-fast.pdf", mime_type="application/pdf",
            size_bytes=1, sha256="e" * 64, status="ready",
        ))
        db.add(Message(
            partition_id=conversation.partition_id,
            conversation_id=conversation.id,
            author_user_id=None,
            role="assistant",
            content="上一轮已经核验过的回答【S1】",
            citations_json=citations,
            trace_json={"steps": []},
        ))
        await db.commit()

    graph = _CaptureInitialStateGraph()
    service = AgentService(graph, agent_db_factory)
    await service.run(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="不要重新检索，把刚才的结论压缩成 Markdown 表格。",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="documents",
        client_request_id="55555555-5555-4555-8555-555555555555",
    )

    assert graph.state is not None
    assert graph.state["context_action"] == "transform"
    assert graph.state["context_source_answer"] == "上一轮已经核验过的回答【S1】"
    assert graph.state["context_source_citations"] == citations


@pytest.mark.asyncio
async def test_service_binds_plain_consent_to_the_pending_supplement_in_same_conversation(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    _, _, pending = await _create_pending_supplement(agent_db_factory, conversation)

    graph = _CaptureInitialStateGraph()
    service = AgentService(graph, agent_db_factory)
    await service.run(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="允许",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="fallback",
        client_request_id="66666666-6666-4666-8666-666666666666",
    )

    assert graph.state is not None
    assert graph.state["context_action"] == "supplement"
    assert graph.state["context_supplement_request"]["source_run_id"] == pending["source_run_id"]
    assert graph.state["context_supplement_request"]["status"] == "reserved"


@pytest.mark.asyncio
async def test_service_carries_source_modes_for_cross_mode_fast_path_guards(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    _, _, _ = await _create_pending_supplement(agent_db_factory, conversation)

    graph = _CaptureInitialStateGraph()
    service = AgentService(graph, agent_db_factory)
    await service.run(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="允许",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="documents",
        client_request_id="67676767-6767-4767-8767-676767676767",
    )

    assert graph.state is not None
    assert graph.state["context_action"] == "supplement"
    assert graph.state["retrieval_mode"] == "documents"
    assert graph.state["context_source_retrieval_mode"] == "fallback"


@pytest.mark.asyncio
async def test_pending_supplement_survives_an_unrelated_inserted_turn(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    source_run, _, _ = await _create_pending_supplement(agent_db_factory, conversation)
    inserted_turn_graph = _CaptureAndPersistGraph(agent_db_factory)
    await AgentService(inserted_turn_graph, agent_db_factory).run(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="我先看一下。",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="fallback",
        client_request_id="20202020-2020-4020-8020-101010101010",
    )
    assert inserted_turn_graph.state is not None
    assert inserted_turn_graph.state["context_action"] is None

    graph = _CaptureAndPersistGraph(agent_db_factory)
    result = await AgentService(graph, agent_db_factory).run(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="补充这部分知识",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="fallback",
        client_request_id="20202020-2020-4020-8020-202020202020",
    )

    assert graph.state is not None
    assert graph.state["context_action"] == "supplement"
    async with agent_db_factory() as db:
        persisted_source = await db.get(AgentRun, source_run.id)
        persisted_message = await db.get(Message, source_run.assistant_message_id)
    assert persisted_source is not None
    assert persisted_message is not None
    assert persisted_source.trace_json["supplement"] == {
        **graph.state["context_supplement_request"],
        "status": "consumed",
        "consumed_by_run_id": result["run_id"],
    }
    assert persisted_message.trace_json["supplement"] == persisted_source.trace_json["supplement"]


@pytest.mark.asyncio
async def test_pending_supplement_survives_more_than_fifty_ordinary_runs(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    source_run, _, _ = await _create_pending_supplement(agent_db_factory, conversation)
    async with agent_db_factory() as db:
        for index in range(55):
            message = Message(
                partition_id=conversation.partition_id,
                conversation_id=conversation.id,
                author_user_id=conversation.created_by,
                role="user",
                content=f"ordinary message {index}",
                citations_json=[],
            )
            db.add(message)
            await db.flush()
            db.add(AgentRun(
                partition_id=conversation.partition_id,
                conversation_id=conversation.id,
                requested_by=conversation.created_by,
                client_request_id=f"70707070-7070-4070-8070-{index:012d}",
                user_message_id=message.id,
                knowledge_base_ids_json=["kb-1"],
                retrieval_mode="fallback",
                status="completed",
                trace_json={"steps": []},
                started_at=datetime.now(UTC) + timedelta(seconds=index + 1),
                finished_at=datetime.now(UTC) + timedelta(seconds=index + 1),
                created_at=datetime.now(UTC) + timedelta(seconds=index + 1),
            ))
        await db.commit()

    graph = _CaptureAndPersistGraph(agent_db_factory)
    await AgentService(graph, agent_db_factory).run(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="允许补充",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="fallback",
        client_request_id="71717171-7171-4171-8171-717171717171",
    )

    assert graph.state is not None and graph.state["context_action"] == "supplement"
    assert graph.state["context_supplement_request"]["source_run_id"] == source_run.id


@pytest.mark.asyncio
async def test_consumed_supplement_cannot_be_used_twice(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    source_run, _, _ = await _create_pending_supplement(agent_db_factory, conversation)
    first_graph = _CaptureAndPersistGraph(agent_db_factory)
    first = await AgentService(first_graph, agent_db_factory).run(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="允许补充模型知识",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="fallback",
        client_request_id="30303030-3030-4030-8030-303030303030",
    )

    second_graph = _CaptureAndPersistGraph(agent_db_factory)
    await AgentService(second_graph, agent_db_factory).run(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="同意",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="fallback",
        client_request_id="30303030-3030-4030-8030-404040404040",
    )

    assert first_graph.state is not None and first_graph.state["context_action"] == "supplement"
    assert second_graph.state is not None and second_graph.state["context_action"] is None
    async with agent_db_factory() as db:
        persisted_source = await db.get(AgentRun, source_run.id)
    assert persisted_source.trace_json["supplement"]["consumed_by_run_id"] == first["run_id"]


@pytest.mark.asyncio
async def test_cancelled_supplement_returns_to_required_and_can_be_retried(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    source_run, _, _ = await _create_pending_supplement(agent_db_factory, conversation)
    blocking = _BlockingGraph()
    service = AgentService(blocking, agent_db_factory)
    task = asyncio.create_task(service.run(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="允许",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="fallback",
        client_request_id="40404040-4040-4040-8040-404040404040",
    ))
    await blocking.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    async with agent_db_factory() as db:
        after_cancel = await db.get(AgentRun, source_run.id)
    assert after_cancel.trace_json["supplement"] == {
        "status": "required",
        "source_run_id": source_run.id,
        "original_question": "解释 DSAP 论文，并在证据不足时请求补充许可。",
        "target_document_names": ["DSAP_AAAI2026.pdf"],
    }

    retry_graph = _CaptureAndPersistGraph(agent_db_factory)
    result = await AgentService(retry_graph, agent_db_factory).run(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="可以使用模型知识",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="fallback",
        client_request_id="40404040-4040-4040-8040-505050505050",
    )
    async with agent_db_factory() as db:
        after_retry = await db.get(AgentRun, source_run.id)
    assert after_retry.trace_json["supplement"]["status"] == "consumed"
    assert after_retry.trace_json["supplement"]["consumed_by_run_id"] == result["run_id"]


@pytest.mark.asyncio
async def test_failed_supplement_returns_to_required_in_both_trace_copies(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    source_run, source_message, required = await _create_pending_supplement(
        agent_db_factory, conversation
    )
    with pytest.raises(AgentExecutionError):
        await AgentService(
            _CaptureAndPersistGraph(agent_db_factory, fail=True),
            agent_db_factory,
        ).run(
            partition_id=conversation.partition_id,
            user_id=conversation.created_by,
            conversation_id=conversation.id,
            user_message="允许补充",
            knowledge_base_ids=["kb-1"],
            retrieval_mode="fallback",
            client_request_id="45454545-4545-4545-8545-454545454545",
        )

    async with agent_db_factory() as db:
        persisted_source = await db.get(AgentRun, source_run.id)
        persisted_message = await db.get(Message, source_message.id)
    assert persisted_source.trace_json["supplement"] == required
    assert persisted_message.trace_json["supplement"] == required


@pytest.mark.asyncio
async def test_supplement_reservation_compare_and_swap_has_one_winner(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    _, _, required = await _create_pending_supplement(agent_db_factory, conversation)
    states = SupplementStateService()
    async with agent_db_factory() as db:
        first = await states.reserve(
            db, pending=required, reserved_by_run_id="consumer-one"
        )
        await db.commit()
    async with agent_db_factory() as db:
        second = await states.reserve(
            db, pending=required, reserved_by_run_id="consumer-two"
        )
        await db.commit()

    assert first is not None and first["reserved_by_run_id"] == "consumer-one"
    assert second is None


@pytest.mark.asyncio
async def test_streaming_supplement_consumes_the_reserved_action(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    source_run, _, _ = await _create_pending_supplement(agent_db_factory, conversation)
    events = [
        event
        async for event in AgentService(
            _CaptureAndPersistGraph(agent_db_factory), agent_db_factory
        ).run_stream(
            partition_id=conversation.partition_id,
            user_id=conversation.created_by,
            conversation_id=conversation.id,
            user_message="用模型知识补充吧",
            knowledge_base_ids=["kb-1"],
            retrieval_mode="fallback",
            client_request_id="46464646-4646-4646-8646-464646464646",
        )
    ]

    assert events[-1].startswith("event: done")
    done = _sse_payload(events[-1])
    async with agent_db_factory() as db:
        persisted_source = await db.get(AgentRun, source_run.id)
    assert persisted_source.trace_json["supplement"]["status"] == "consumed"
    assert persisted_source.trace_json["supplement"]["consumed_by_run_id"] == done["run_id"]


@pytest.mark.parametrize("events_before_close", [1, 2])
@pytest.mark.asyncio
async def test_early_stream_close_releases_reserved_supplement(
    agent_db_factory: async_sessionmaker[AsyncSession],
    events_before_close: int,
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    source_run, _, required = await _create_pending_supplement(
        agent_db_factory, conversation
    )
    client_request_id = (
        "47474747-4747-4747-8747-474747474701"
        if events_before_close == 1
        else "47474747-4747-4747-8747-474747474702"
    )
    stream = AgentService(_BlockingGraph(), agent_db_factory).run_stream(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="允许",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="fallback",
        client_request_id=client_request_id,
    )

    for _ in range(events_before_close):
        await anext(stream)
    await stream.aclose()

    async with agent_db_factory() as db:
        consumer_run = await db.scalar(
            select(AgentRun).where(
                AgentRun.client_request_id == client_request_id
            )
        )
        persisted_source = await db.get(AgentRun, source_run.id)
    assert consumer_run is not None and consumer_run.status == "cancelled"
    assert persisted_source.trace_json["supplement"] == required


@pytest.mark.parametrize(
    "new_task",
    [
        "请重新检索最新官方资料。",
        "改为根据 Another_Report.pdf 重新回答。",
        "另外，请解释量子纠错的基本原理。",
        "不用补充了，先这样。",
        "给我讲讲 Transformer 的基本原理。",
    ],
)
@pytest.mark.asyncio
async def test_new_retrieval_task_supersedes_pending_supplement(
    agent_db_factory: async_sessionmaker[AsyncSession],
    new_task: str,
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    source_run, _, _ = await _create_pending_supplement(agent_db_factory, conversation)
    graph = _CaptureAndPersistGraph(agent_db_factory)
    result = await AgentService(graph, agent_db_factory).run(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message=new_task,
        knowledge_base_ids=["kb-1"],
        retrieval_mode="fallback",
        client_request_id=(
            "50505050-5050-4050-8050-505050505050"
            if "重新检索" in new_task
            else "50505050-5050-4050-8050-606060606060"
        ),
    )

    assert graph.state is not None and graph.state["context_action"] is None
    async with agent_db_factory() as db:
        persisted_source = await db.get(AgentRun, source_run.id)
    assert persisted_source.trace_json["supplement"]["status"] == "superseded"
    assert persisted_source.trace_json["supplement"]["superseded_by_run_id"] == result["run_id"]


@pytest.mark.asyncio
async def test_stream_announces_evidence_screening_before_the_merge_node_finishes(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    release_merge = asyncio.Event()

    async def web_search(_state: RAGState) -> dict:
        return {"trace": [{"node": "web_search", "duration_ms": 12, "result_count": 8}]}

    async def grade_and_merge(_state: RAGState) -> dict:
        await release_merge.wait()
        return {}

    builder = StateGraph(RAGState)
    builder.add_node("web_search", web_search)
    builder.add_node("grade_and_merge", grade_and_merge)
    builder.add_edge(START, "web_search")
    builder.add_edge("web_search", "grade_and_merge")
    builder.add_edge("grade_and_merge", END)
    stream = AgentService(builder.compile(), agent_db_factory).run_stream(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="Question",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="fallback",
        client_request_id="12345678-1234-4234-8234-847263915012",
    )

    events = [await asyncio.wait_for(anext(stream), timeout=1) for _ in range(4)]

    await stream.aclose()

    active_events = [
        _sse_payload(event)
        for event in events
        if event.startswith("event: status")
        and _sse_payload(event).get("state") == "active"
    ]
    assert any(event["stage"] == "grade_and_merge_evidence" for event in active_events)


@pytest.mark.asyncio
async def test_failed_idempotency_key_returns_conflict_without_duplicate(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    await _create_existing_run(
        agent_db_factory,
        conversation,
        status="failed",
        client_request_id="11111111-1111-4111-8111-111111111111",
    )
    service = AgentService(_NeverGraph(), agent_db_factory)

    with pytest.raises(RunNotRetryableError):
        await service.run(
            partition_id=conversation.partition_id,
            user_id=conversation.created_by,
            conversation_id=conversation.id,
            user_message="Question",
            knowledge_base_ids=["kb-1"],
            retrieval_mode="documents",
            client_request_id="11111111-1111-4111-8111-111111111111",
        )

    async with agent_db_factory() as db:
        runs = list((await db.scalars(select(AgentRun))).all())
        messages = list((await db.scalars(select(Message))).all())
    assert len(runs) == 1
    assert len(messages) == 1


@pytest.mark.asyncio
async def test_agent_service_rejects_conversation_owned_by_another_user(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory, user_id="owner")
    service = AgentService(_NeverGraph(), agent_db_factory)

    with pytest.raises(PartitionNotFoundError):
        await service.run(
            partition_id=conversation.partition_id,
            user_id="attacker",
            conversation_id=conversation.id,
            user_message="Question",
            knowledge_base_ids=["kb-1"],
            retrieval_mode="documents",
            client_request_id="22222222-2222-4222-8222-222222222222",
        )


@pytest.mark.asyncio
async def test_non_streaming_cancellation_marks_run_cancelled(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    graph = _BlockingGraph()
    service = AgentService(graph, agent_db_factory)
    client_request_id = "33333333-3333-4333-8333-333333333333"
    task = asyncio.create_task(service.run(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="Question",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="documents",
        client_request_id=client_request_id,
    ))
    await graph.started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    async with agent_db_factory() as db:
        run = await db.scalar(
            select(AgentRun).where(AgentRun.client_request_id == client_request_id)
        )
    assert run is not None
    assert run.status == "cancelled"


@pytest.mark.asyncio
async def test_streaming_consumer_cancellation_stops_graph_task(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    graph = _BlockingGraph()
    service = AgentService(graph, agent_db_factory)
    client_request_id = "44444444-4444-4444-8444-444444444444"
    stream = service.run_stream(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="Question",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="documents",
        client_request_id=client_request_id,
    )

    assert "event: run" in await anext(stream)
    assert "event: status" in await anext(stream)
    consumer = asyncio.create_task(anext(stream))
    await graph.started.wait()
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    with suppress(StopAsyncIteration):
        await anext(stream)

    await asyncio.wait_for(graph.cancelled.wait(), timeout=1)
    async with agent_db_factory() as db:
        run = await db.scalar(
            select(AgentRun).where(AgentRun.client_request_id == client_request_id)
        )
    assert run is not None
    assert run.status == "cancelled"


def _sse_payload(raw_event: str) -> dict:
    data = next(line[6:] for line in raw_event.splitlines() if line.startswith("data: "))
    return json.loads(data)


@pytest.mark.asyncio
async def test_streaming_emits_graph_progress_and_incremental_answer(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    service = AgentService(
        _compiled_persistence_graph(agent_db_factory), agent_db_factory
    )
    events = [
        event
        async for event in service.run_stream(
            partition_id=conversation.partition_id,
            user_id=conversation.created_by,
            conversation_id=conversation.id,
            user_message="Question",
            knowledge_base_ids=["kb-1"],
            retrieval_mode="documents",
            client_request_id="99999999-9999-4999-8999-999999999999",
        )
    ]

    statuses = [
        _sse_payload(event) for event in events if event.startswith("event: status")
    ]
    tokens = [
        _sse_payload(event)["text"]
        for event in events
        if event.startswith("event: token")
    ]

    assert statuses[0]["stage"] == "starting"
    assert any(status["stage"] == "answer" for status in statuses)
    assert any(status["stage"] == "persist_result" for status in statuses)
    assert "".join(tokens) == "Grounded answer"
    assert len(tokens) > 1
    assert events[-1].startswith("event: done")
    assert _sse_payload(events[-1])["final_answer"] == "Grounded answer"


@pytest.mark.asyncio
async def test_native_chunk_arrives_before_graph_persistence_finishes(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    release = asyncio.Event()

    async def answer(_state: RAGState) -> dict:
        publish_answer_chunk("Compare sources.", reasoning=True)
        publish_answer_chunk("First provider delta")
        await release.wait()
        return {
            "draft_answer": "First provider delta and final text",
            "citations": [],
            "citation_valid": True,
            "trace": [{"node": "answer", "result": "ok"}],
        }

    builder = StateGraph(RAGState)
    builder.add_node("answer", answer)
    builder.add_node("persist", make_persist_result_node(agent_db_factory))
    builder.add_edge(START, "answer")
    builder.add_edge("answer", "persist")
    builder.add_edge("persist", END)
    service = AgentService(builder.compile(), agent_db_factory)
    stream = service.run_stream(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="Question",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="documents",
        client_request_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    )

    assert (await anext(stream)).startswith("event: run")
    assert (await anext(stream)).startswith("event: status")
    thought_event = await asyncio.wait_for(anext(stream), timeout=1)
    assert thought_event.startswith("event: reasoning")
    assert _sse_payload(thought_event)["text"] == "Compare sources."
    streaming_status = await asyncio.wait_for(anext(stream), timeout=1)
    assert streaming_status.startswith("event: status")
    assert _sse_payload(streaming_status)["stage"] == "streaming_answer"
    token_event = await asyncio.wait_for(anext(stream), timeout=1)
    assert token_event.startswith("event: token")
    assert _sse_payload(token_event)["text"] == "First provider delta"

    async with agent_db_factory() as db:
        run = await db.scalar(
            select(AgentRun).where(
                AgentRun.client_request_id
                == "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            )
        )
        assistant_count = len(list((await db.scalars(
            select(Message).where(Message.role == "assistant")
        )).all()))
    assert run is not None and run.status == "running"
    assert assistant_count == 0

    release.set()
    remaining_events = [event async for event in stream]
    assert remaining_events[-1].startswith("event: done")
    message_id = _sse_payload(remaining_events[-1])["message_id"]
    async with agent_db_factory() as db:
        assistant = await db.get(Message, message_id)
        assert assistant.reasoning_content == "Compare sources."
        assert "Compare sources." not in (assistant.content + str(assistant.trace_json))
        history = await service._load_recent_messages(
            db, conversation.partition_id, conversation.id
        )
        assert history[-1].content == assistant.content
        assert "Compare sources." not in str(history)


@pytest.mark.asyncio
async def test_partial_stream_failure_never_persists_an_assistant_message(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)

    async def answer(_state: RAGState) -> dict:
        publish_answer_chunk("Visible but incomplete")
        return {
            "failure_reason": "provider stream failed",
            "draft_answer": "Visible but incomplete",
            "trace": [{"node": "answer", "result": "failure"}],
        }

    builder = StateGraph(RAGState)
    builder.add_node("answer", answer)
    builder.add_node("persist", make_persist_result_node(agent_db_factory))
    builder.add_edge(START, "answer")
    builder.add_edge("answer", "persist")
    builder.add_edge("persist", END)
    service = AgentService(builder.compile(), agent_db_factory)
    events = [
        event
        async for event in service.run_stream(
            partition_id=conversation.partition_id,
            user_id=conversation.created_by,
            conversation_id=conversation.id,
            user_message="Question",
            knowledge_base_ids=["kb-1"],
            retrieval_mode="documents",
            client_request_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        )
    ]

    assert any(event.startswith("event: token") for event in events)
    assert events[-1].startswith("event: error")
    async with agent_db_factory() as db:
        run = await db.scalar(
            select(AgentRun).where(
                AgentRun.client_request_id
                == "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
            )
        )
        assistants = list((await db.scalars(
            select(Message).where(Message.role == "assistant")
        )).all())
    assert run is not None and run.status == "failed"
    assert assistants == []


@pytest.mark.asyncio
async def test_stream_request_timeout_cancels_active_graph(
    agent_db_factory: async_sessionmaker[AsyncSession],
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "request_timeout_seconds", 0.01)
    monkeypatch.setattr(settings, "sse_progress_poll_interval_seconds", 0.005)
    conversation = await _create_conversation(agent_db_factory)
    graph = _BlockingGraph()
    service = AgentService(graph, agent_db_factory)

    events = [
        event
        async for event in service.run_stream(
            partition_id=conversation.partition_id,
            user_id=conversation.created_by,
            conversation_id=conversation.id,
            user_message="Question",
            knowledge_base_ids=["kb-1"],
            retrieval_mode="documents",
            client_request_id="cccccccc-cccc-4ccc-8ccc-cccccccccccc",
        )
    ]

    assert events[-1].startswith("event: error")
    assert _sse_payload(events[-1])["error"]["code"] == "REQUEST_TIMEOUT"
    assert graph.cancelled.is_set()


@pytest.mark.asyncio
async def test_run_metadata_and_cancellation_are_requester_scoped(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    run = await _create_existing_run(
        agent_db_factory,
        conversation,
        status="running",
        client_request_id="55555555-5555-4555-8555-555555555555",
    )
    attacker_scope = PartitionScope("attacker", conversation.partition_id, "viewer")

    async with agent_db_factory() as db:
        from app.services.conversation import ConversationService

        service = ConversationService(db)
        assert await service.get_run(attacker_scope, run.id) is None
        with pytest.raises(PartitionNotFoundError):
            await service.cancel_run(attacker_scope, run.id)


def _compiled_persistence_graph(
    factory: async_sessionmaker[AsyncSession],
    *,
    fail: bool = False,
):
    async def answer(_state: RAGState) -> dict:
        if fail:
            return {
                "failure_reason": "model unavailable",
                "trace": [{"node": "answer", "result": "failure"}],
            }
        publish_answer_chunk("Grounded ")
        publish_answer_chunk("answer")
        return {
            "draft_answer": "Grounded answer",
            "citations": [],
            "citation_valid": True,
            "trace": [{"node": "answer", "result": "ok"}],
        }

    builder = StateGraph(RAGState)
    builder.add_node("answer", answer)
    builder.add_node("persist", make_persist_result_node(factory))
    builder.add_edge(START, "answer")
    builder.add_edge("answer", "persist")
    builder.add_edge("persist", END)
    return builder.compile()


@pytest.mark.asyncio
@pytest.mark.parametrize("title_pending", [True, False])
async def test_chat_api_applies_effort_and_names_the_conversation(
    agent_db_factory: async_sessionmaker[AsyncSession], monkeypatch, title_pending,
) -> None:
    conversation = await _create_conversation(
        agent_db_factory, title=DEFAULT_CONVERSATION_TITLE, title_pending=title_pending,
    )
    async with agent_db_factory() as db:
        db.add(KnowledgeBase(
            id="kb-1", partition_id=conversation.partition_id, name="Test library",
            embedding_model="test-model", embedding_dimension=3,
            created_by=conversation.created_by,
        ))
        await db.commit()

    async def answer_deltas(_messages):
        yield AIMessageChunk(content="Grounded answer")

    model = Mock()
    model.bind.return_value.astream = answer_deltas
    builder = StateGraph(RAGState)
    builder.add_node("answer", make_direct_response_node(model))
    builder.add_node("persist", make_persist_result_node(agent_db_factory))
    builder.add_edge(START, "answer")
    builder.add_edge("answer", "persist")
    builder.add_edge("persist", END)
    service = AgentService(builder.compile(), agent_db_factory)
    monkeypatch.setattr(chat_api, "get_agent_service", lambda: service)

    async def db_dependency():
        async with agent_db_factory() as db:
            yield db

    app = FastAPI()
    app.include_router(chat_api.router)
    app.dependency_overrides[get_db] = db_dependency
    app.dependency_overrides[get_partition_scope] = lambda: PartitionScope(
        conversation.created_by, conversation.partition_id, "owner"
    )
    app.dependency_overrides[legacy_egress] = lambda: None

    path = f"/partitions/{conversation.partition_id}/conversations/{conversation.id}/messages"
    body = {"content": "  First\n   research question  ", "knowledge_base_ids": ["kb-1"]}
    expected_title = "First research question" if title_pending else DEFAULT_CONVERSATION_TITLE
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for endpoint, effort in ((path + "/stream", "low"), (path, "high")):
            response = await client.post(endpoint, json={
                **body, "client_request_id": str(uuid4()), "reasoning_effort": effort,
            })
            assert response.status_code == 200
            assert "Grounded answer" in response.text
            assert model.bind.call_args.kwargs["reasoning_effort"] == effort
            if endpoint.endswith("/stream"):
                run_frame = response.text.split("\n\n", 1)[0]
                assert _sse_payload(run_frame)["conversation_title"] == expected_title
            body["content"] = "A follow-up question"

        invalid = await client.post(path + "/stream", json={
            **body, "client_request_id": str(uuid4()), "reasoning_effort": "medium",
        })
        assert invalid.status_code == 422
    assert model.bind.call_count == 2
    async with agent_db_factory() as db:
        stored = await db.get(Conversation, conversation.id)
        assert stored.title == expected_title
        assert not stored.title_pending


@pytest.mark.asyncio
async def test_real_langgraph_run_persists_answer_and_completes_run(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    service = AgentService(_compiled_persistence_graph(agent_db_factory), agent_db_factory)

    result = await service.run(
        partition_id=conversation.partition_id,
        user_id=conversation.created_by,
        conversation_id=conversation.id,
        user_message="Question",
        knowledge_base_ids=["kb-1"],
        retrieval_mode="documents",
        client_request_id="66666666-6666-4666-8666-666666666666",
    )

    async with agent_db_factory() as db:
        run = await db.get(AgentRun, result["run_id"])
        assistant = await db.get(Message, run.assistant_message_id if run else "")
    assert run is not None
    assert run.status == "completed"
    assert assistant is not None
    assert assistant.content == "Grounded answer"


@pytest.mark.asyncio
async def test_node_failure_is_observable_and_does_not_persist_template_answer(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation = await _create_conversation(agent_db_factory)
    service = AgentService(
        _compiled_persistence_graph(agent_db_factory, fail=True), agent_db_factory
    )

    with pytest.raises(AgentExecutionError):
        await service.run(
            partition_id=conversation.partition_id,
            user_id=conversation.created_by,
            conversation_id=conversation.id,
            user_message="Question",
            knowledge_base_ids=["kb-1"],
            retrieval_mode="documents",
            client_request_id="77777777-7777-4777-8777-777777777777",
        )

    async with agent_db_factory() as db:
        run = await db.scalar(
            select(AgentRun).where(
                AgentRun.client_request_id == "77777777-7777-4777-8777-777777777777"
            )
        )
        assistant_count = len(list((await db.scalars(
            select(Message).where(Message.role == "assistant")
        )).all()))
    assert run is not None
    assert run.status == "failed"
    assert run.error_code == "AGENT_EXECUTION_FAILED"
    assert assistant_count == 0


@pytest.mark.asyncio
async def test_authenticated_request_releases_sqlite_lock_before_agent_write(
    agent_db_factory: async_sessionmaker[AsyncSession],
) -> None:
    token = "integration-session-token"
    async with agent_db_factory() as db:
        user = User(
            id="authenticated-user",
            username="authenticated",
            display_name="Authenticated User",
            password_hash="unused",
            status="active",
            is_system_admin=False,
        )
        conversation = Conversation(
            partition_id="partition-1",
            created_by=user.id,
            title="Authenticated conversation",
            retrieval_mode="documents",
        )
        session = AuthSession(
            user_id=user.id,
            token_digest=compute_token_digest(token),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            last_seen_at=datetime.now(UTC),
        )
        db.add_all([user, conversation, session])
        await db.commit()

    async with agent_db_factory() as request_db:
        current_user = await get_current_user(
            Request({"type": "http", "method": "POST", "path": "/"}),
            request_db,
            token,
        )
        service = AgentService(
            _compiled_persistence_graph(agent_db_factory), agent_db_factory
        )
        result = await service.run(
            partition_id=conversation.partition_id,
            user_id=current_user.id,
            conversation_id=conversation.id,
            user_message="Question",
            knowledge_base_ids=["kb-1"],
            retrieval_mode="documents",
            client_request_id="88888888-8888-4888-8888-888888888888",
        )

    assert result["answer"] == "Grounded answer"
