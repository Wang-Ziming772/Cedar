"""Exercise retry admission, graph routing and source validation using a private test DB."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.documents import Document as Chunk
from langchain_core.messages import AIMessageChunk
from sqlalchemy import delete, func, select

from app.agent.document_reading import pin_chunks, span_item
from app.agent.evidence_retry import KEY, record_inputs
from app.agent.graph import build_graph
from app.agent.nodes import make_persist_result_node, make_validate_scope_node
from app.agent.service import AgentService
from app.api.deps import PartitionScope
from app.core.errors import AgentExecutionError, AppError, RunNotRetryableError
from app.db.models import AgentRun, Conversation, Document, Message, PartitionMember
from app.db.models.source import EvidenceSpan, SourceVersion
from app.llm.factory import LLMFactory
from app.services.conversation import ConversationService
from app.verification.sources import digest
from tests.unit.test_verification_runtime import AUTHOR, COLLEAGUE, PARTITION
from tests.unit.test_verification_runtime import verification_db as verification_db

pytestmark = pytest.mark.asyncio
QUESTION = "报告中保留的默认值是什么？"
SCOPE = PartitionScope(AUTHOR, PARTITION, "owner")
REQUEST = {
    "partition_id": PARTITION,
    "user_id": AUTHOR,
    "conversation_id": "research",
    "knowledge_base_ids": ["kb"],
    "document_ids": ["old"],
    "retrieval_mode": "documents",
    "user_message": QUESTION,
}


class Interrupted:
    def __init__(self, factory, chunk=False):
        self.db = factory
        self.chunk = chunk

    async def ainvoke(self, state, config):
        state.update(await make_validate_scope_node(self.db)(state))
        async with self.db() as db:
            span = await db.get(EvidenceSpan, "old-span")
            item = span_item(span, "old.md", QUESTION, {})
            if self.chunk:
                item = {
                    "document_id": "old",
                    "chunk_id": "chunk",
                    "content": span.text,
                    "content_sha256": span.sha256,
                    "source_type": "document",
                }
                if self.chunk == "adjacent":
                    item["structure_neighbor"] = True
                else:
                    await pin_chunks(db, state, [item])
        await record_inputs(self.db, state, [item])
        state.update(failure_reason="interrupted", trace=[{"node": "generate_answer"}])
        await make_persist_result_node(self.db)(state)
        return state


class Answer:
    def __init__(self):
        self.calls = 0

    def bind(self, **kw):
        return self

    async def astream(self, messages):
        self.calls += 1
        assert "An exact previous value" in messages[-1].content
        assert "partial answer" not in messages[-1].content
        yield AIMessageChunk(content="An exact previous value with context【S1】。")


async def interrupted(factory, monkeypatch, *, chunk=False):
    async with factory() as db:
        span = await db.get(EvidenceSpan, "old-span")
        span.sha256 = digest(span.text)
        version = await db.get(SourceVersion, "old")
        version.original_path = "old.md"
        db.add(
            Conversation(
                id="research",
                partition_id=PARTITION,
                created_by=AUTHOR,
                title="Example",
                retrieval_mode="documents",
            )
        )
        await db.commit()
    with pytest.raises(AgentExecutionError):
        await AgentService(Interrupted(factory, chunk), factory).run(
            **REQUEST, client_request_id="failed"
        )
    async with factory() as db:
        source = await db.scalar(select(AgentRun))
        assert source.status == "failed" and source.trace_json[KEY]["items"]
        trace = json.dumps(source.trace_json, ensure_ascii=False)
        assert span.text not in trace and QUESTION not in trace
        info = await ConversationService(db).get_run(SCOPE, source.id)
        assert info["can_retry_evidence"] and KEY not in info["trace"]
    model = Answer()
    llms = SimpleNamespace(fast_model=Mock(), reasoning_model=model, intent_router=None)
    monkeypatch.setattr(LLMFactory, "get_instance", lambda: llms)
    retriever = Mock()
    retriever.retrieve = AsyncMock(side_effect=AssertionError("unexpected retrieval"))
    retriever.retrieve_exact_chunks = AsyncMock(
        return_value=[
            Chunk(
                page_content=span.text,
                metadata={
                    "document_id": "old",
                    "chunk_id": "chunk",
                    "content_sha256": digest(span.text),
                },
            )
        ]
    )
    graph = build_graph(
        db_session_factory=factory, hybrid_retriever=retriever, web_search_service=Mock()
    )
    return (
        AgentService(graph, factory),
        model,
        retriever,
        {
            **REQUEST,
            "client_request_id": "retry",
            "retry_from_run_id": source.id,
        },
    )


@pytest.mark.parametrize("chunk", [False, True, "adjacent"])
async def test_retry_skips_planning_but_rechecks_citations_and_keeps_one_question(
    verification_db, monkeypatch, chunk
):
    service, model, retriever, request = await interrupted(
        verification_db, monkeypatch, chunk=chunk
    )
    result = await service.run(**request)
    assert model.calls == 1 and result["citations"][0]["span_id"] == "old-span"
    assert not retriever.retrieve.called
    assert retriever.retrieve_exact_chunks.await_count == int(bool(chunk))
    steps = [step["node"] for step in result["trace"]]
    assert steps[:3] == ["validate_scope", "restore_evidence", "generate_answer"]
    assert "validate_citations" in steps
    replay = await service.run(**request)
    assert replay["answer"] == result["answer"] and model.calls == 1
    async with verification_db() as db:
        history = await ConversationService(db).get_messages(SCOPE, "research")
        assert [item["role"] for item in history] == ["user", "assistant"]
        assert {item["run_id"] for item in history} == {result["run_id"]}
    with pytest.raises(RunNotRetryableError):
        await service.run(**{**request, "client_request_id": "again"})
    assert model.calls == 1


@pytest.mark.parametrize(
    "update",
    [
        {"user_message": QUESTION + "!!"},
        {"document_ids": ["new"]},
        {"document_ids": None},
        {"knowledge_base_ids": ["kb", "other"]},
        {"user_id": COLLEAGUE},
        {"conversation_id": "other"},
        {"allow_supplement": True},
        {"retry_from_run_id": "missing"},
    ],
)
async def test_changed_turn_cannot_replay(verification_db, monkeypatch, update):
    service, model, _, request = await interrupted(verification_db, monkeypatch)
    with pytest.raises(AppError):
        await service.run(**{**request, **update})
    async with verification_db() as db:
        assert await db.scalar(select(func.count(AgentRun.id))) == 1
    assert not model.calls


@pytest.mark.parametrize("change", ["span", "build", "file", "deleted", "revoked", "chunk"])
async def test_changed_or_revoked_source_never_reaches_provider(
    verification_db,
    monkeypatch,
    change,
):
    service, model, retriever, request = await interrupted(
        verification_db, monkeypatch, chunk=change == "chunk"
    )
    async with verification_db() as db:
        if change == "span":
            (await db.get(EvidenceSpan, "old-span")).text = "replaced text"
        elif change == "build":
            (await db.get(SourceVersion, "old")).active_build_id = "new-build"
        elif change == "file":
            (await db.get(Document, "old")).sha256 = "replaced"
        elif change == "deleted":
            (await db.get(Document, "old")).status = "deleting"
        elif change == "revoked":
            await db.execute(delete(PartitionMember).where(PartitionMember.user_id == AUTHOR))
        else:
            retriever.retrieve_exact_chunks.return_value[0].page_content = "altered"
        await db.commit()
    stream = "".join([frame async for frame in service.run_stream(**request)])
    assert "event: error" in stream and "event: token" not in stream
    assert "previous value" not in stream
    assert not model.calls and not retriever.retrieve.called
    async with verification_db() as db:
        assert await db.scalar(select(func.count(Message.id))) == 1


async def test_idempotent_stream_reissues_citations_without_private_snapshot(
    verification_db,
    monkeypatch,
):
    service, model, _, request = await interrupted(verification_db, monkeypatch, chunk=True)
    result = await service.run(**request)
    stream = "".join([event async for event in service.run_stream(**request)])
    assert "event: citations" in stream and "event: done" in stream
    assert "document_evidence_snapshot" not in stream and KEY not in stream
    async with verification_db() as db:
        info = await ConversationService(db).get_run(SCOPE, result["run_id"])
        assert "document_evidence_snapshot" not in info["trace"]
    wrong = {**request, "user_message": "different question"}
    with pytest.raises(RunNotRetryableError):
        await service.run(**wrong)
    refused = "".join([event async for event in service.run_stream(**wrong)])
    assert "event: error" in refused and "event: done" not in refused
    assert "previous value" not in refused and model.calls == 1


async def test_retry_does_not_silently_cut_eight_previously_admitted_items(monkeypatch):
    from app.agent.nodes import make_generate_answer_node
    from app.llm.token_budget import TokenBudget

    items = [
        {
            "source_type": "document",
            "document_id": "a",
            "span_id": f"item{i}",
            "title": "file.md",
            "content": f"An exact previous value {i}",
        }
        for i in range(8)
    ]
    state = {
        "standalone_question": "Q",
        "target_document_ids": ["a"],
        "knowledge_policy": "strict_sources",
        "relevant_evidence": items,
        "retry_from_run_id": "prior",
    }
    model = Answer()
    node = make_generate_answer_node(model, TokenBudget())
    answer = await node(state)
    assert [i["span_id"] for i in answer["relevant_evidence"]] == [f"item{i}" for i in range(8)]
    monkeypatch.setattr(TokenBudget, "fit_evidence_within_budget", lambda *a, **kw: (items[:4], 10))
    with pytest.raises(RunNotRetryableError):
        await node(state)
    assert model.calls == 1
