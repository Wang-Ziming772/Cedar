"""Offline HTTP and graph regressions for research without local documents."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.evidence_snapshot import build_document_evidence_snapshot
from app.agent.graph import build_graph
from app.agent.nodes import make_prepare_question_node, make_validate_scope_node
from app.agent.react_tools import ReactTools, user_web_candidates
from app.agent.routing import route_after_prepare
from app.agent.schemas import SeparatedEvidenceGrade, WebQueryPlan
from app.agent.service import AgentService
from app.api.deps import CurrentUser, get_current_user
from app.api.error_handlers import register_error_handlers
from app.api.v1 import chat
from app.core.config import settings
from app.db.base import Base
from app.db.models import Document, KnowledgeBase, Partition, PartitionMember, User
from app.db.session import get_db
from app.embeddings.factory import EmbeddingFactory
from app.llm.factory import LLMFactory
from app.llm.ollama import OllamaIntentDecision
from app.schemas.chat import CitationResponse
from app.verification.policy import PartitionEgressPolicy
from app.web_search.base import FetchedPage, WebSearchResult

PARTITION = "public-research"
USER = "researcher"
URL = "https://docs.polaris.example/record"
FACT = "Polaris Gateway was retired on 2026-10-01."


@pytest.fixture
async def public_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "research_executor", "react")
    monkeypatch.setattr(settings, "web_search_enabled", True)
    monkeypatch.setattr(settings, "ollama_intent_router_enabled", True)
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'public.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        db.add(User(id=USER, username=USER, display_name="Researcher", password_hash="x"))
        db.add(Partition(id=PARTITION, name="Public", slug="public", created_by=USER))
        db.add(PartitionMember(partition_id=PARTITION, user_id=USER, role="owner"))
        await db.commit()
    try:
        yield factory
    finally:
        await engine.dispose()


def _app(factory, monkeypatch, service=None):
    async def db_dependency():
        async with factory() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(chat.router)
    app.dependency_overrides[get_db] = db_dependency
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        USER, USER, "Researcher", False
    )
    if service is not None:
        monkeypatch.setattr(chat, "get_agent_service", lambda: service)
    return app


def _kb(kb_id, partition=PARTITION):
    return KnowledgeBase(
        id=kb_id,
        partition_id=partition,
        name=kb_id,
        created_by=USER,
        embedding_model="test",
        embedding_dimension=3,
    )


def _document(document_id, kb_id, status):
    return Document(
        id=document_id,
        partition_id=PARTITION,
        knowledge_base_id=kb_id,
        uploaded_by=USER,
        original_name=f"{document_id}.txt",
        stored_path=f"{document_id}.txt",
        mime_type="text/plain",
        size_bytes=1,
        sha256=document_id,
        status=status,
    )


def _frames(response):
    return [
        (frame.splitlines()[0].removeprefix("event: "), json.loads(frame.split("data: ", 1)[1]))
        for frame in response.text.split("\n\n")
        if frame.startswith("event:")
    ]


def _message(content):
    return {"content": content, "client_request_id": str(uuid4()), "response_language": "en"}


@pytest.mark.parametrize(
    ("kb_status", "direct_url", "first_stream", "chinese"),
    [
        (None, False, True, False),
        (None, True, False, True),
        ("pending", True, False, False),
        ("ready", True, False, False),
        ("ready", False, False, "public-only"),
    ],
    ids=[
        "empty-workspace-search-stream",
        "chinese-public-url",
        "pending-kb-explicit-url",
        "ready-kb-public-url",
        "ready-kb-public-only-papers",
    ],
)
async def test_public_research_http_graph_and_history_without_local_retrieval(
    public_db,
    monkeypatch,
    kb_status,
    direct_url,
    first_stream,
    chinese,
):
    if kb_status:
        async with public_db() as db:
            db.add(_kb("selected-kb"))
            db.add(_document("selected-doc", "selected-kb", kb_status))
            await db.commit()

    observed_prompts = []

    async def decide(messages):
        payload = json.loads(messages[1].content)
        observed_prompts.append(payload)
        results = [message for message in messages if isinstance(message, ToolMessage)]
        if not results and direct_url:
            candidate = payload["user_web_links"][0]["candidate_id"]
            return AIMessage(
                content="",
                tool_calls=[
                    {"name": "open_web_source", "id": "open", "args": {"candidate_id": candidate}}
                ],
            )
        if not results:
            return AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_web", "id": "search", "args": {"query": "Polaris retirement"}}
                ],
            )
        if results[-1].tool_call_id == "search":
            candidate = json.loads(results[-1].content)["candidates"][0]["candidate_id"]
            return AIMessage(
                content="",
                tool_calls=[
                    {"name": "open_web_source", "id": "open", "args": {"candidate_id": candidate}}
                ],
            )
        return AIMessage(content="")

    async def fetch(url, *, authorize_url, allow_pdf):
        assert url == URL and allow_pdf
        await authorize_url(url)
        return FetchedPage(
            url=url,
            final_url=url,
            title="Polaris retirement",
            content=FACT,
            content_length=len(FACT),
            mime_type="text/plain",
            fetched_at=datetime.now(UTC),
        )

    async def answer(messages):
        prompt = messages[-1].content
        # Both synthesis and a context-only transformation must retain the source marker.
        if FACT in prompt:
            marker = re.search(r'<source id="(S\d+)"', prompt)
            source_id = marker.group(1) if marker else "S1"
            yield AIMessageChunk(content=f"Polaris was retired【{source_id}】.")
        else:
            raise AssertionError("the answer must be grounded in the public source")

    fast = Mock()
    fast.bind_tools.return_value.ainvoke = AsyncMock(side_effect=decide)
    structured = Mock()
    structured.bind.return_value.ainvoke = AsyncMock(
        return_value={
            "parsed": SeparatedEvidenceGrade(
                relevant_document_ids=[],
                relevant_web_ids=["W0"],
                sufficient=True,
                freshness_covered=True,
            )
        }
    )
    fast.with_structured_output.return_value = structured
    reasoning = Mock()
    reasoning.bind.return_value.astream = answer
    monkeypatch.setattr(
        LLMFactory,
        "get_instance",
        lambda: SimpleNamespace(
            fast_model=fast,
            reasoning_model=reasoning,
            intent_router=None,
        ),
    )
    fetch_mock = AsyncMock(side_effect=fetch)
    monkeypatch.setattr("app.verification.web_source.SafeWebFetcher.fetch", fetch_mock)
    embed_query = Mock(side_effect=AssertionError("embedding must not run"))
    embed_documents = Mock(side_effect=AssertionError("embedding must not run"))
    monkeypatch.setattr(EmbeddingFactory, "embed_query", embed_query)
    monkeypatch.setattr(EmbeddingFactory, "embed_documents", embed_documents)
    retrieve = AsyncMock(side_effect=AssertionError("local retrieval must not run"))
    exact = AsyncMock(side_effect=AssertionError("local index must not run"))
    retriever = SimpleNamespace(retrieve=retrieve, retrieve_exact_chunks=exact)
    discover = AsyncMock(
        return_value=[
            WebSearchResult(
                title="Polaris retirement",
                url=URL,
                snippet=FACT,
            )
        ]
    )
    graph = build_graph(
        db_session_factory=public_db,
        hybrid_retriever=retriever,
        web_search_service=SimpleNamespace(discover=discover),
    )
    service = AgentService(graph, public_db)
    app = _app(public_db, monkeypatch, service)
    base = f"/partitions/{PARTITION}/conversations"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_body = {"retrieval_mode": "hybrid"}
        if kb_status:
            create_body["knowledge_base_ids"] = ["selected-kb"]
        created = await client.post(base, json=create_body)
        assert created.status_code == 201, created.text
        conversation = created.json()
        assert conversation["knowledge_base_ids"] == (["selected-kb"] if kb_status else [])
        path = f"{base}/{conversation['id']}/messages"
        if chinese == "public-only":
            question = "查找 Polaris 的公开研究，只引用论文。"
        elif chinese:
            question = f"请读 {URL}，仅根据原文回答是否退役。"
        elif direct_url:
            question = f"Open {URL} and explain the Polaris retirement."
        else:
            question = "Research the public Polaris retirement and cite sources."
        response = await client.post(
            path + ("/stream" if first_stream else ""), json=_message(question)
        )
        assert response.status_code == 200, response.text
        if first_stream:
            frames = _frames(response)
            assert not [payload for event, payload in frames if event == "error"], frames
            [done] = [payload for event, payload in frames if event == "done"]
            [cited] = [payload for event, payload in frames if event == "citations"]
            answer_text, citations, run_id = done["final_answer"], cited["items"], done["run_id"]
        else:
            body = response.json()
            answer_text, citations, run_id = body["content"], body["citations"], body["run_id"]
        assert "Polaris was retired" in answer_text
        assert [(item["source_type"], item["url"], item["quote"]) for item in citations] == [
            ("web", URL, FACT)
        ]
        run = await client.get(f"/partitions/{PARTITION}/runs/{run_id}")
        assert run.json()["knowledge_base_ids"] == (["selected-kb"] if kb_status else [])

        followup = await client.post(
            path + ("" if first_stream else "/stream"),
            json=_message("Reformat the previous answer as a table."),
        )
        assert followup.status_code == 200, followup.text
        if not first_stream:
            frames = _frames(followup)
            assert not [payload for event, payload in frames if event == "error"], frames
            [followup_citations] = [
                payload["items"] for event, payload in frames if event == "citations"
            ]
        else:
            followup_citations = followup.json()["citations"]

        # SSE omits optional fields which JSON response models include as null.
        def normalize(items):
            return [CitationResponse.model_validate(item) for item in items]

        assert normalize(followup_citations) == normalize(citations)
        history = await client.get(path)
        assert history.status_code == 200
        assert [message["role"] for message in history.json()] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert normalize(history.json()[1]["citations"]) == normalize(citations)
        assert normalize(history.json()[3]["citations"]) == normalize(citations)

    assert observed_prompts
    assert all(
        "document_unsearched" not in prompt["required_source_gaps"] for prompt in observed_prompts
    )
    if kb_status != "ready":
        assert all("selected_documents" not in prompt for prompt in observed_prompts)
    tool_names = {
        tool["function"]["name"] for call in fast.bind_tools.call_args_list for tool in call.args[0]
    }
    assert "search_documents" not in tool_names
    retrieve.assert_not_awaited()
    exact.assert_not_awaited()
    embed_query.assert_not_called()
    embed_documents.assert_not_called()
    assert discover.await_count == (0 if direct_url else 1)
    fetch_mock.assert_awaited_once()


async def test_public_url_same_as_prior_local_pdf_does_not_lock_or_retrieve_it(public_db):
    async with public_db() as db:
        db.add(_kb("ready-kb"))
        document = _document("ready-doc", "ready-kb", "ready")
        document.original_name = "paper.pdf"
        db.add(document)
        await db.commit()

    question = "请读 https://papers.example/paper.pdf，重新核验这篇论文，仅根据原文回答。"
    state = {
        "partition_id": PARTITION,
        "user_id": USER,
        "retrieval_mode": "hybrid",
        "knowledge_base_ids": ["ready-kb"],
        "original_question": question,
        "prior_document_evidence": [
            {
                "source_type": "document",
                "document_id": "ready-doc",
                "chunk_id": "old-chunk",
                "content": "Previously cited local document",
            }
        ],
        "messages": [],
    }
    scope = await make_validate_scope_node(public_db)(state)
    assert not scope.get("failure_reason")
    assert scope["source_lock"] == "none"
    assert scope["target_document_ids"] == []

    router = SimpleNamespace(
        classify=AsyncMock(
            return_value=OllamaIntentDecision(
                intent="knowledge_query",
                standalone_question=question,
                needs_fresh_information=False,
                requires_document_retrieval=True,
                retrieval_scope="focused",
                knowledge_policy="strict_sources",
            )
        )
    )
    prepared = await make_prepare_question_node(None, intent_router=router)(state | scope)
    current = state | scope | prepared
    assert route_after_prepare(current) == "plan_web_queries"
    retrieve, exact = AsyncMock(), AsyncMock()
    tools = ReactTools(
        SimpleNamespace(retrieve=retrieve, retrieve_exact_chunks=exact),
        SimpleNamespace(),
        public_db,
    )
    assert tools.web_allowed(current)
    assert (await tools.search_documents(current, "paper")).status == "rejected"
    assert await tools.revalidate_prior_documents(current) == []
    retrieve.assert_not_awaited()
    exact.assert_not_awaited()

    for local_question in (
        "只用我上传的 PDF，仅根据原文回答，不要联网。",
        "只查选中的资料，不要联网访问 https://papers.example/paper.pdf。",
    ):
        local_state = state | {"original_question": local_question}
        local_scope = await make_validate_scope_node(public_db)(local_state)
        local_prepared = await make_prepare_question_node(None, intent_router=router)(
            local_state | local_scope
        )
        local_current = local_state | local_scope | local_prepared
        assert local_scope["source_lock"] == "named_document"
        assert local_scope["target_document_ids"] == ["ready-doc"]
        assert route_after_prepare(local_current) == "plan_document_queries"
        assert not tools.web_allowed(local_current)


async def test_empty_scope_filters_document_snapshots_and_keeps_membership(public_db):
    async with public_db() as db:
        db.add(_kb("ready-kb"))
        db.add(_document("ready-doc", "ready-kb", "ready"))
        await db.commit()
        snapshot = build_document_evidence_snapshot(
            [
                {
                    "source_type": "document",
                    "document_id": "ready-doc",
                    "chunk_id": "chunk",
                    "title": "Private document",
                    "quote": "Private local fact",
                }
            ]
        )
        service = AgentService(None, public_db)
        assert (
            await service._filter_prior_document_evidence(
                db,
                partition_id=PARTITION,
                knowledge_base_ids=[],
                snapshot=snapshot,
            )
            == []
        )
        selected = await service._filter_prior_document_evidence(
            db,
            partition_id=PARTITION,
            knowledge_base_ids=["ready-kb"],
            snapshot=snapshot,
        )
        assert [item["document_id"] for item in selected] == ["ready-doc"]

    validate = make_validate_scope_node(public_db)
    state = {
        "partition_id": PARTITION,
        "user_id": USER,
        "retrieval_mode": "hybrid",
        "knowledge_base_ids": [],
        "original_question": "Research a public question",
    }
    accepted = await validate(state)
    assert not accepted.get("failure_reason")
    assert accepted["knowledge_base_ids"] == []
    assert accepted["available_documents"] == []
    denied = await validate({**state, "user_id": "not-a-member"})
    assert denied.get("failure_reason")


async def test_http_empty_scope_preserves_kb_mode_and_membership_boundaries(public_db, monkeypatch):
    async with public_db() as db:
        db.add(Partition(id="other", name="Other", slug="other", created_by=USER))
        db.add_all([_kb("ready-kb"), _kb("pending-kb"), _kb("outside-kb", "other")])
        db.add_all(
            [
                _document("ready-doc", "ready-kb", "ready"),
                _document("pending-doc", "pending-kb", "pending"),
            ]
        )
        await db.commit()
    app = _app(public_db, monkeypatch)
    base = f"/partitions/{PARTITION}/conversations"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for kb_id in ("missing-kb", "outside-kb"):
            invalid = await client.post(
                base, json={"retrieval_mode": "hybrid", "knowledge_base_ids": [kb_id]}
            )
            assert invalid.status_code == 400
        for mode in ("documents", "fallback"):
            empty = await client.post(base, json={"retrieval_mode": mode, "knowledge_base_ids": []})
            assert empty.status_code in (400, 422)
            pending = await client.post(
                base, json={"retrieval_mode": mode, "knowledge_base_ids": ["pending-kb"]}
            )
            assert pending.status_code == 400
        ready = await client.post(
            base, json={"retrieval_mode": "documents", "knowledge_base_ids": ["ready-kb"]}
        )
        assert ready.status_code == 201
        path = f"{base}/{ready.json()['id']}"
        cleared = await client.patch(
            path, json={"retrieval_mode": "hybrid", "knowledge_base_ids": []}
        )
        assert cleared.status_code == 200 and cleared.json()["knowledge_base_ids"] == []
        for payload in ({"retrieval_mode": "documents"}, {"knowledge_base_ids": ["outside-kb"]}):
            rejected = await client.patch(path, json=payload)
            assert rejected.status_code in (400, 422)
        for endpoint in ("/messages", "/messages/stream"):
            rejected = await client.post(
                path + endpoint,
                json={
                    **_message("Research a question"),
                    "knowledge_base_ids": ["outside-kb"],
                },
            )
            assert rejected.status_code == 400
            rejected = await client.post(
                path + endpoint,
                json={
                    **_message("Research a question"),
                    "retrieval_mode": "documents",
                },
            )
            assert rejected.status_code in (400, 422)

        async with public_db() as db:
            member = await db.get(PartitionMember, (PARTITION, USER))
            await db.delete(member)
            await db.commit()
        assert (await client.get(path)).status_code == 404
        assert (
            await client.post(path + "/messages", json=_message("Research again"))
        ).status_code == 404


async def test_empty_scope_still_obeys_cloud_egress_policy(public_db, monkeypatch):
    app = _app(public_db, monkeypatch)
    base = f"/partitions/{PARTITION}/conversations"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            base, json={"retrieval_mode": "hybrid", "knowledge_base_ids": []}
        )
        assert created.status_code == 201
        async with public_db() as db:
            db.add(PartitionEgressPolicy(partition_id=PARTITION, policy={"allow_cloud": False}))
            await db.commit()
        path = f"{base}/{created.json()['id']}/messages"
        for suffix in ("", "/stream"):
            response = await client.post(path + suffix, json=_message("Research a public question"))
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "FORBIDDEN"


@pytest.mark.parametrize("policy", [{"allow_web": False}, {"allowed_domains": ["example.com"]}])
async def test_empty_scope_still_obeys_web_egress_policy(public_db, monkeypatch, policy):
    fetch = AsyncMock(side_effect=AssertionError("network must not be contacted"))
    monkeypatch.setattr("app.verification.web_source.SafeWebFetcher.fetch", fetch)
    tools = ReactTools(SimpleNamespace(), SimpleNamespace(), public_db)

    class Service:
        async def run(self, **request):
            state = {
                "partition_id": request["partition_id"],
                "user_id": request["user_id"],
                "knowledge_base_ids": request["knowledge_base_ids"],
                "retrieval_mode": "hybrid",
                "original_question": request["user_message"],
            }
            [candidate] = user_web_candidates(state)
            await tools.open_web_source(state, candidate["candidate_id"])
            raise AssertionError("the web policy should reject the request")

    app = _app(public_db, monkeypatch, Service())
    base = f"/partitions/{PARTITION}/conversations"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            base, json={"retrieval_mode": "hybrid", "knowledge_base_ids": []}
        )
        assert created.status_code == 201
        async with public_db() as db:
            db.add(PartitionEgressPolicy(partition_id=PARTITION, policy=policy))
            await db.commit()
        response = await client.post(
            f"{base}/{created.json()['id']}/messages", json=_message(f"Open {URL}")
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "FORBIDDEN"
    fetch.assert_not_awaited()


@pytest.mark.parametrize(
    ("executor", "question"),
    [
        ("react", "不要联网、仅用上传的文件回答退役日期。"),
        ("workflow", "只用我上传的 PDF 回答退役日期。"),
        ("react", "只查选中的资料，回答退役日期。"),
    ],
)
async def test_only_selected_documents_does_not_reach_web_when_none_are_ready(
    public_db,
    monkeypatch,
    executor,
    question,
):
    monkeypatch.setattr(settings, "research_executor", executor)
    async with public_db() as db:
        db.add(_kb("pending-kb"))
        db.add(_document("pending-doc", "pending-kb", "pending"))
        await db.commit()
    fast, reasoning = Mock(), Mock()
    monkeypatch.setattr(
        LLMFactory,
        "get_instance",
        lambda: SimpleNamespace(
            fast_model=fast,
            reasoning_model=reasoning,
            intent_router=None,
        ),
    )
    retrieve = AsyncMock(side_effect=AssertionError("local retrieval must not run"))
    discover = AsyncMock(side_effect=AssertionError("network must not run"))
    search = AsyncMock(side_effect=AssertionError("network must not run"))
    graph = build_graph(
        db_session_factory=public_db,
        hybrid_retriever=SimpleNamespace(retrieve=retrieve),
        web_search_service=SimpleNamespace(discover=discover, search=search),
    )
    app = _app(public_db, monkeypatch, AgentService(graph, public_db))
    base = f"/partitions/{PARTITION}/conversations"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            base,
            json={
                "retrieval_mode": "hybrid",
                "knowledge_base_ids": ["pending-kb"],
            },
        )
        assert created.status_code == 201
        response = await client.post(
            f"{base}/{created.json()['id']}/messages",
            json=_message(question),
        )
        assert response.status_code == 200, response.text
        assert response.json()["citations"] == []
        assert response.json()["content"]
    retrieve.assert_not_awaited()
    discover.assert_not_awaited()
    search.assert_not_awaited()
    reasoning.bind.assert_not_called()


async def test_workflow_public_research_empty_scope_skips_local_retrieval(public_db, monkeypatch):
    monkeypatch.setattr(settings, "research_executor", "workflow")
    fast, reasoning = Mock(), Mock()

    def structured(schema, **_kwargs):
        model = Mock()
        result = (
            WebQueryPlan(queries=["Polaris retirement"])
            if schema is WebQueryPlan
            else SeparatedEvidenceGrade(
                relevant_document_ids=[],
                relevant_web_ids=["W0"],
                sufficient=True,
                freshness_covered=True,
            )
        )
        model.bind.return_value.ainvoke = AsyncMock(return_value={"parsed": result})
        return model

    async def answer(messages):
        assert FACT in messages[-1].content
        yield AIMessageChunk(content="Polaris was retired【S1】.")

    fast.with_structured_output.side_effect = structured
    reasoning.bind.return_value.astream = answer
    monkeypatch.setattr(
        LLMFactory,
        "get_instance",
        lambda: SimpleNamespace(
            fast_model=fast,
            reasoning_model=reasoning,
            intent_router=None,
        ),
    )
    retrieve = AsyncMock(side_effect=AssertionError("local retrieval must not run"))
    search = AsyncMock(
        return_value=[
            {
                "title": "Polaris retirement",
                "url": URL,
                "content": FACT,
                "snippet": FACT,
                "provider_score": 1.0,
            }
        ]
    )
    graph = build_graph(
        db_session_factory=public_db,
        hybrid_retriever=SimpleNamespace(retrieve=retrieve),
        web_search_service=SimpleNamespace(search=search),
    )
    app = _app(public_db, monkeypatch, AgentService(graph, public_db))
    base = f"/partitions/{PARTITION}/conversations"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            base, json={"retrieval_mode": "hybrid", "knowledge_base_ids": []}
        )
        assert created.status_code == 201
        response = await client.post(
            f"{base}/{created.json()['id']}/messages",
            json=_message("Research the public Polaris retirement and cite sources."),
        )
        assert response.status_code == 200, response.text
        assert [(item["source_type"], item["url"]) for item in response.json()["citations"]] == [
            ("web", URL)
        ]
    search.assert_awaited_once()
    retrieve.assert_not_awaited()
