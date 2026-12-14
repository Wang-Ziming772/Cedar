"""Offline contracts for the research executor through the real service and graph."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pymupdf
import pytest
from langchain_core.documents import Document as SearchChunk
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent.graph import build_graph
from app.agent.nodes import _extract_inline_citations
from app.agent.react_controller import make_react_action_node, make_react_decision_node
from app.agent.react_tools import ReactTools, user_web_candidates
from app.agent.schemas import SeparatedEvidenceGrade, WebQueryPlan
from app.agent.service import AgentService
from app.api.deps import PartitionScope
from app.api.v1.sources import original_source
from app.core.config import settings
from app.db.base import Base
from app.db.models import (
    AgentRun,
    Conversation,
    Document,
    KnowledgeBase,
    Message,
    Partition,
    PartitionMember,
    User,
)
from app.db.models.source import EvidenceSpan, ParseBuild, Source, SourceVersion
from app.llm.factory import LLMFactory
from app.llm.token_budget import TokenBudget
from app.verification.sources import SourceNotFoundError
from app.web_search.base import FetchedPage, WebSearchResult

GUIDE = "Cedar Guide.pdf"
DOC_QUERY = "recommended API interface and version"
API_NAME = "Polaris Gateway"
API_VERSION = "2.7"
GUIDE_TEXT = f"The recommended API is {API_NAME} version {API_VERSION}."
RELEASE_ID = "POLARIS-2026-07"
FIRST_QUERY = f"{API_NAME} {API_VERSION} deprecation"
SECOND_QUERY = f"{RELEASE_ID} effective retirement"
NOTICE = f"{API_NAME} {API_VERSION} is scheduled for retirement. Track {RELEASE_ID}."
RECORD = f"{RELEASE_ID} confirms that {API_NAME} {API_VERSION} was retired on 2026-10-01."
OFFICIAL_URL = "https://docs.polaris.example/retirement"


@pytest.fixture
async def research_db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'research.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        await engine.dispose()


@pytest.fixture
async def research_request(research_db, monkeypatch):
    monkeypatch.setattr(settings, "research_executor", "react")
    monkeypatch.setattr(settings, "web_search_enabled", True)
    monkeypatch.setattr(settings, "web_search_max_queries", 2)
    monkeypatch.setattr(settings, "web_search_max_pages", 4)
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)
    research_db.add_all(
        [
            User(id="user-1", username="researcher", display_name="Researcher", password_hash="x"),
            Partition(id="partition-1", name="Research", slug="research", created_by="user-1"),
            PartitionMember(partition_id="partition-1", user_id="user-1"),
            KnowledgeBase(
                id="kb-1",
                partition_id="partition-1",
                name="Product guides",
                created_by="user-1",
                embedding_model="test-embedding",
                embedding_dimension=1024,
            ),
            _ready_document("doc-1", GUIDE, "a"),
            _ready_document("outside-doc", "Other Guide.pdf", "b"),
            Conversation(
                id="conversation-1",
                partition_id="partition-1",
                created_by="user-1",
                title="Verify supported API",
                retrieval_mode="hybrid",
            ),
        ]
    )
    await research_db.commit()
    return {
        "partition_id": "partition-1",
        "user_id": "user-1",
        "conversation_id": "conversation-1",
        "knowledge_base_ids": ["kb-1"],
        "user_message": (
            f"Is the API recommended by {GUIDE} still supported today? "
            "Use only https://docs.polaris.example for web verification."
        ),
        "retrieval_mode": "hybrid",
        "client_request_id": "e36931c4-440e-4b3d-a907-707a0f686a7a",
        "response_language": "en",
    }


def _ready_document(document_id, name, hash_digit):
    return Document(
        id=document_id,
        partition_id="partition-1",
        knowledge_base_id="kb-1",
        uploaded_by="user-1",
        original_name=name,
        stored_path=f"partition-1/kb-1/{name}",
        mime_type="application/pdf",
        size_bytes=100,
        sha256=hash_digit * 64,
        status="ready",
    )


def _tool_call(call_id, name, **args):
    return AIMessage(
        content="Unpublished tool-selection text",
        tool_calls=[{"name": name, "id": call_id, "args": args}],
    )


def _document_chunk(document_id="doc-1"):
    return SearchChunk(
        page_content=GUIDE_TEXT,
        metadata={
            "document_id": document_id,
            "chunk_id": "guide-chunk",
            "title": GUIDE,
            "page": 7,
            "chunk_index": 0,
            "partition_id": "partition-1",
            "knowledge_base_id": "kb-1",
        },
    )


@pytest.fixture
def models(monkeypatch):
    factory = SimpleNamespace(fast_model=Mock(), reasoning_model=Mock(), intent_router=None)
    monkeypatch.setattr(LLMFactory, "get_instance", lambda: factory)
    return factory


def _build_service(engine, retriever, web, saver=None):
    factory = async_sessionmaker(engine, expire_on_commit=False)
    graph = build_graph(
        db_session_factory=factory,
        hybrid_retriever=retriever,
        web_search_service=web,
        checkpointer=saver,
    )
    return AgentService(graph=graph, db_session_factory=factory), graph


def _structured_model(result):
    model = Mock()
    model.bind.return_value.ainvoke = AsyncMock(return_value={"parsed": result})
    return model


class _FinalAnswer:
    def __init__(self, verified):
        self.verified = verified
        self.prompts = []
        self.chunks = []

    def bind(self, **_kwargs):
        return self

    async def astream(self, messages):
        prompt = messages[-1].content
        self.prompts.append(prompt)
        source_ids = {
            text.strip(): source_id
            for source_id, text in re.findall(
                r'<source id="(S\d+)" type="\w+"(?: (?:page|file|section)="[^"]*")*>'
                r'\n(.*?)\n</source>',
                prompt, re.S,
            )
        }
        self.chunks = [
            f"The guide recommends {API_NAME} {API_VERSION}【{source_ids[GUIDE_TEXT]}】. "
        ]
        if self.verified:
            self.chunks.append(
                f"The official record confirms retirement on 2026-10-01【{source_ids[RECORD]}】."
            )
        else:
            assert RECORD not in source_ids
            assert "The required official source did not verify the claim" in messages[0].content
            assert "A planned change is not proof that it took effect" in messages[0].content
            self.chunks.append("I could not verify whether the retirement took effect.")
        for chunk in self.chunks:
            yield AIMessageChunk(content=chunk)


@pytest.mark.parametrize(
    ("streaming", "verified"),
    [(False, True), (True, True), (False, False)],
    ids=["run", "stream", "unverified"],
)
async def test_research_follows_new_evidence_and_persists_citations(
    research_db, tmp_path, research_request, models, streaming, verified, monkeypatch
):
    async def decide(messages):
        results = [message for message in messages if isinstance(message, ToolMessage)]
        ids = [message.tool_call_id for message in results]
        if not results:
            assert API_NAME not in str(messages)
            return _tool_call("find-api", "search_documents", query=DOC_QUERY)
        if ids == ["find-api"] and f"{API_NAME} version {API_VERSION}" in results[-1].content:
            return _tool_call("find-notice", "search_web", query=FIRST_QUERY)
        if ids == ["find-api", "find-notice"] and RELEASE_ID in results[-1].content:
            return _tool_call(
                "verify-record", "search_web", query=SECOND_QUERY,
                domain="docs.polaris.example", start_date="2026-09-01",
            )
        if ids == ["find-api", "find-notice", "verify-record"]:
            candidates = json.loads(results[-1 if verified else -2].content)["candidates"]
            assert not json.loads(results[-1].content)["evidence"]
            return _tool_call(
                "open-record", "open_web_source", candidate_id=candidates[0]["candidate_id"]
            )
        else:
            assert ids == ["find-api", "find-notice", "verify-record", "open-record"]
            assert (RECORD in results[-1].content) is verified
        return AIMessage(content="Unpublished completion text")

    async def discover(partition_id, query, **kwargs):
        assert partition_id == "partition-1"
        assert kwargs["allowed_domains"] == ("docs.polaris.example",)
        if query == FIRST_QUERY:
            return [WebSearchResult(
                title="Planned retirement",
                url="https://docs.polaris.example/planned",
                snippet=NOTICE,
            )]
        assert query == SECOND_QUERY
        assert kwargs["start_date"].isoformat() == "2026-09-01"
        return [WebSearchResult(
            title="Retirement record", url=OFFICIAL_URL, snippet="Draft retirement listing",
        )] if verified else []

    async def fetch(url, *, authorize_url, allow_pdf):
        assert allow_pdf
        await authorize_url(url)
        if not verified:
            assert url.endswith("/planned")
            return None
        assert url == OFFICIAL_URL
        body = f'<meta property="article:published_time" content="2026-10-01"><p>{RECORD}</p>'
        return FetchedPage(
            url=url, final_url=url, title="Retirement record", content=body,
            content_length=len(body), mime_type="text/html", fetched_at=datetime.now(UTC),
        )

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    fetch_page = AsyncMock(side_effect=fetch)
    monkeypatch.setattr("app.verification.web_source.SafeWebFetcher.fetch", fetch_page)

    fast = models.fast_model
    decision = AsyncMock(side_effect=decide)
    fast.bind_tools.return_value.ainvoke = decision
    fast.with_structured_output.return_value = _structured_model(
        SeparatedEvidenceGrade(
            relevant_document_ids=["D0"],
            relevant_web_ids=["W0"] if verified else [],
            sufficient=verified,
            freshness_covered=verified,
        )
    )
    reasoning = models.reasoning_model = _FinalAnswer(verified)
    retriever = SimpleNamespace(
        retrieve=AsyncMock(return_value=[_document_chunk()]),
        retrieve_structure_chunks=AsyncMock(return_value=[]),
    )
    web = SimpleNamespace(discover=AsyncMock(side_effect=discover))

    checkpoint_path = str(tmp_path / "react.db")
    async with AsyncSqliteSaver.from_conn_string(checkpoint_path) as saver:
        service, graph = _build_service(research_db.bind, retriever, web, saver)
        if streaming:
            events = [
                (raw.splitlines()[0].removeprefix("event: "), json.loads(raw.split("data: ", 1)[1]))
                async for raw in service.run_stream(**research_request)
                if raw.startswith("event:")
            ]
            assert not [payload for event, payload in events if event == "error"]
            [done] = [payload for event, payload in events if event == "done"]
            [cited] = [payload for event, payload in events if event == "citations"]
            assert [payload["text"] for event, payload in events if event == "token"] == (
                reasoning.chunks
            )
            assert any(
                event == "status" and payload["stage"].startswith("react_action")
                for event, payload in events
            )
            answer, citations, run_id = done["final_answer"], cited["items"], done["run_id"]
        else:
            result = await service.run(**research_request)
            assert [entry["node"] for entry in result["trace"][:2]] == [
                "validate_scope",
                "prepare_question",
            ]
            answer, citations, run_id = result["answer"], result["citations"], result["run_id"]

        thread_id = f"partition-1:conversation-1:{run_id}"
        history = [
            snapshot.values
            async for snapshot in graph.aget_state_history(
                {"configurable": {"thread_id": thread_id}}
            )
        ]
        assert any(
            state.get("react_actions") == 1
            and state["document_evidence"][0]["chunk_id"] == "guide-chunk"
            and any(
                isinstance(message, ToolMessage) and message.tool_call_id == "find-api"
                for message in state.get("react_messages", [])
            )
            for state in history
        )

        repeated = await service.run(**research_request)
        assert (repeated["run_id"], repeated["answer"], repeated["citations"]) == (
            run_id,
            answer,
            citations,
        )

    expected_decisions = 5
    assert decision.await_count == expected_decisions
    assert web.discover.await_count == 2
    fetch_page.assert_awaited_once()
    assert retriever.retrieve.await_args.kwargs["document_ids"] == ["doc-1"]
    assert len(reasoning.prompts) == 1
    assert NOTICE not in reasoning.prompts[0]
    assert "".join(reasoning.chunks) in answer
    document_citation, *web_citations = citations
    assert (document_citation["document_id"], document_citation["chunk_id"]) == (
        "doc-1",
        "guide-chunk",
    )
    assert [(item["url"], item["quote"]) for item in web_citations] == (
        [(OFFICIAL_URL, RECORD)] if verified else []
    )
    if verified:
        [citation] = web_citations
        span = await research_db.get(EvidenceSpan, citation["span_id"])
        assert span and span.source_version_id == citation["source_version_id"]
        assert citation["quote"] == span.text

    run = await research_db.get(AgentRun, run_id)
    [assistant] = (
        await research_db.scalars(select(Message).where(Message.role == "assistant"))
    ).all()
    assert run.status == "completed"
    assert (assistant.id, assistant.content, assistant.citations_json) == (
        run.assistant_message_id,
        answer,
        citations,
    )

    if streaming:
        await research_db.rollback()

        async def transform(messages):
            prompt = messages[-1].content
            assert answer in prompt
            assert GUIDE_TEXT in prompt
            assert RECORD in prompt
            document_id, web_id = (citation["source_id"] for citation in citations)
            yield AIMessageChunk(
                content=(
                    "| Recommended interface | Support status |\n| --- | --- |\n"
                    f"| {API_NAME} {API_VERSION}【{document_id}】 | Retired【{web_id}】 |"
                )
            )

        models.reasoning_model = Mock()
        models.reasoning_model.bind.return_value.astream.side_effect = transform
        reopened_engine = create_async_engine(research_db.bind.url)
        try:
            async with AsyncSqliteSaver.from_conn_string(checkpoint_path) as reopened_saver:
                reopened_service, _ = _build_service(
                    reopened_engine,
                    retriever,
                    web,
                    reopened_saver,
                )
                transformed = await reopened_service.run(
                    **(
                        research_request
                        | {
                            "user_message": "Reformat the previous answer as a table.",
                            "client_request_id": "ac672de8-ca99-4b77-8a58-d50f0f86b9a0",
                        }
                    )
                )
        finally:
            await reopened_engine.dispose()

        assert "context_response" in [entry["node"] for entry in transformed["trace"]]
        assert "| Recommended interface | Support status |" in transformed["answer"]
        assert transformed["citations"] == citations
        assert decision.await_count == expected_decisions
        assert web.discover.await_count == 2


async def test_research_exact_lookup_enables_page_expansion(research_db, research_request):
    research_db.add_all([
        Source(id="doc-1", partition_id="partition-1", knowledge_base_id="kb-1",
               identity="doc-1", kind="document"),
        SourceVersion(
            id="doc-1", source_id="doc-1", partition_id="partition-1",
            knowledge_base_id="kb-1", document_id="doc-1", kind="document",
            original_name=GUIDE, mime_type="application/pdf", label="v1", sha256="a" * 64,
            status="ready", active_build_id="build-1",
        ),
        ParseBuild(
            id="build-1", source_version_id="doc-1", parser_version="fixture",
            status="ready", coverage={},
        ),
        *[
            EvidenceSpan(
                id=f"span-{idx}", source_version_id="doc-1", parse_build_id="build-1",
                ordinal=idx, locator={"page": page}, section="Limits", text=content,
                sha256="a" * 64,
            )
            for idx, (page, content) in enumerate([
                (1, "A different page"),
                (2, "CONFIG_KEY = 4"),
                (2, "Available only in enterprise deployments."),
            ])
        ],
    ])
    await research_db.commit()
    tools = ReactTools(SimpleNamespace(), SimpleNamespace(), async_sessionmaker(research_db.bind))
    act = make_react_action_node(tools)
    state = {
        "partition_id": "partition-1", "user_id": "user-1",
        "knowledge_base_ids": ["kb-1"], "retrieval_mode": "hybrid",
        "target_document_ids": ["doc-1"], "source_lock": "named_document",
        "react_messages": [_tool_call(
            "lookup", "find_in_source", source_version_id="doc-1", query="CONFIG_KEY", page=2,
        )],
    }
    found = await act(state)
    [anchor] = found["document_evidence"]
    assert anchor["span_id"] == "span-1"
    expanded = await act({
        **state, **found,
        "react_messages": found["react_messages"] + [
            _tool_call(
                "expand", "expand_document", evidence_id=anchor["evidence_id"], scope="page",
            ),
        ],
    })
    assert [item["span_id"] for item in expanded["document_evidence"]] == ["span-1", "span-2"]
    assert expanded["document_evidence"][-1]["content"] == (
        "Available only in enterprise deployments."
    )


async def test_research_can_open_explicit_link_without_search(
    research_db, research_request, tmp_path, monkeypatch
):
    async def fetch(url, *, authorize_url, allow_pdf):
        assert allow_pdf
        await authorize_url(url)
        return FetchedPage(
            url=url, final_url=url, title="Retirement record", content=RECORD,
            content_length=len(RECORD), mime_type="text/plain", fetched_at=datetime.now(UTC),
        )

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    fetch_page = AsyncMock(side_effect=fetch)
    monkeypatch.setattr("app.verification.web_source.SafeWebFetcher.fetch", fetch_page)
    search = AsyncMock()
    tools = ReactTools(SimpleNamespace(), SimpleNamespace(discover=search),
                       async_sessionmaker(research_db.bind))
    state = {
        "partition_id": "partition-1", "user_id": "user-1",
        "original_question": f"Open {OFFICIAL_URL} and verify the retirement.",
        "retrieval_mode": "hybrid",
    }
    [candidate] = user_web_candidates(state)
    result = await tools.open_web_source(state, candidate["candidate_id"])
    assert result.status == "ok"
    assert result.evidence[0]["content"] == RECORD
    assert (await tools.open_web_source(state, "made-up-id")).status == "rejected"
    search.assert_not_awaited()
    fetch_page.assert_awaited_once()


async def test_research_follows_paper_pdf_and_cites_physical_page(
    research_db, research_request, tmp_path, monkeypatch,
):
    landing_url = "https://papers.example/abstract"
    pdf_url = "https://papers.example/download?id=1"
    fact = "The document encoder was frozen during fine-tuning."
    qualifier = "The index was also held fixed."
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((30, 60), "A study of retrieval-assisted generation")
        page = pdf.new_page()
        page.insert_text((30, 60), fact)
        page.insert_text((30, 120), qualifier)
        original = pdf.tobytes()
    landing = (
        '<head><meta name="citation_pdf_url" content="/download?id=1"></head>'
        "<main><p>A study of retrieval-assisted generation.</p></main>"
    )

    async def fetch(url, *, authorize_url, allow_pdf):
        assert allow_pdf
        await authorize_url(url)
        is_pdf = url == pdf_url
        return FetchedPage(
            url=url, final_url=url, title="Paper", content="" if is_pdf else landing,
            content_length=len(original) if is_pdf else len(landing),
            mime_type="application/pdf" if is_pdf else "text/html", fetched_at=datetime.now(UTC),
            pdf_bytes=original if is_pdf else None,
        )

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(
        "app.verification.web_source.SafeWebFetcher.fetch", AsyncMock(side_effect=fetch),
    )
    tools = ReactTools(SimpleNamespace(), SimpleNamespace(), async_sessionmaker(research_db.bind))
    state = {
        "partition_id": "partition-1", "user_id": "user-1", "retrieval_mode": "hybrid",
        "original_question": f"Which encoder was frozen? Cite the PDF at {landing_url}",
    }
    [lead] = user_web_candidates(state)
    state["react_messages"] = [
        _tool_call("landing", "open_web_source", candidate_id=lead["candidate_id"]),
    ]
    state.update(await make_react_action_node(tools)(state))
    [paper] = state["react_web_candidates"].values()
    assert paper["url"] == pdf_url
    opened = await tools.open_web_source(state, paper["candidate_id"])
    assert opened.evidence[0]["page"] == 2
    assert opened.evidence[0]["content"] == fact
    state["web_evidence"] = opened.evidence
    expanded = await tools.expand_document(state, opened.evidence[0]["evidence_id"], scope="page")
    assert [item["content"] for item in expanded.evidence] == [qualifier]
    citations, errors = _extract_inline_citations(
        "The document encoder remained frozen. 【S1】", opened.evidence,
    )
    assert not errors
    [citation] = citations
    assert citation["page"] == 2
    span = await research_db.get(EvidenceSpan, citation["span_id"])
    assert span.locator["page"] == citation["page"]
    assert span.text == citation["quote"]
    owner = PartitionScope("user-1", "partition-1", "owner")
    saved = await original_source(citation["source_version_id"], owner, research_db)
    assert saved.media_type == "application/pdf"
    assert saved.headers["Content-Disposition"].startswith("inline;")
    assert saved.body == original
    stranger = PartitionScope("stranger", "partition-1", "viewer")
    with pytest.raises(SourceNotFoundError):
        await original_source(citation["source_version_id"], stranger, research_db)


async def test_research_rejects_evidence_outside_named_scope_and_private_web_egress(
    research_db, research_request, models
):
    decision = AsyncMock(
        side_effect=[
            _tool_call("bad-focus", "search_documents", query=DOC_QUERY, document_id="outside-doc"),
            _tool_call("bad-egress", "search_web", query=r"C:\private\customer-rollout.pdf"),
            _tool_call("search-locked", "search_documents", query=DOC_QUERY),
            _tool_call("repeat-locked", "search_documents", query=DOC_QUERY.upper() + "  "),
        ]
    )
    models.fast_model.bind_tools.return_value.ainvoke = decision
    retriever = SimpleNamespace(
        retrieve=AsyncMock(return_value=[_document_chunk("outside-doc")]),
    )
    web = SimpleNamespace(discover=AsyncMock(return_value=[]))
    service, _ = _build_service(research_db.bind, retriever, web)

    result = await service.run(**research_request)

    assert result["citations"] == []
    assert "no document or web evidence" in result["answer"]
    assert decision.await_count == 4
    assert [step["result"] for step in result["trace"] if step["node"] == "react_action"] == [
        "rejected",
        "empty",
        "rejected",
        "empty",
        "reused",
    ]
    models.reasoning_model.bind.assert_not_called()
    assert retriever.retrieve.await_count == 2
    assert all(call.kwargs["document_ids"] == ["doc-1"]
               for call in retriever.retrieve.await_args_list)
    web.discover.assert_not_awaited()


@pytest.mark.parametrize("initial_action", ["finish", "search_web"])
async def test_mixed_research_checks_selected_documents_before_web_or_finish(
    research_db, research_request, models, initial_action,
):
    planned = (
        _tool_call("lookup", "search_web", query=FIRST_QUERY)
        if initial_action == "search_web"
        else AIMessage(content="finish")
    )
    models.fast_model.bind_tools.return_value.ainvoke = AsyncMock(return_value=planned)
    retriever = SimpleNamespace(retrieve=AsyncMock(return_value=[_document_chunk()]))
    web = SimpleNamespace(discover=AsyncMock(return_value=[]))
    tools = ReactTools(retriever, web, async_sessionmaker(research_db.bind))
    state = {
        "partition_id": "partition-1", "user_id": "user-1",
        "knowledge_base_ids": ["kb-1"], "retrieval_mode": "hybrid",
        "standalone_question": DOC_QUERY, "requires_document_retrieval": True,
    }
    updated = await make_react_decision_node(models.fast_model, TokenBudget(), tools)(state)
    assert updated["react_messages"][-1].tool_calls[0]["name"] == "search_documents"
    result = await make_react_action_node(tools)({**state, **updated})
    assert result["trace"][0]["action"] == "search_documents"
    assert result["document_evidence"][0]["content"] == GUIDE_TEXT
    retriever.retrieve.assert_awaited_once()


async def test_cancelling_research_stops_running_tool_before_synthesis(
    research_db, research_request, models
):
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def search(**_kwargs):
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    decision = AsyncMock(return_value=_tool_call("lookup", "search_web", query=FIRST_QUERY))
    models.fast_model.bind_tools.return_value.ainvoke = decision
    web = SimpleNamespace(discover=AsyncMock(side_effect=search))
    service, _ = _build_service(research_db.bind, SimpleNamespace(), web)

    running = asyncio.create_task(service.run(**research_request))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
    finally:
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running

    assert cancelled.is_set()
    decision.assert_awaited_once()
    models.reasoning_model.bind.assert_not_called()
    [run] = (await research_db.scalars(select(AgentRun))).all()
    assert run.status == "cancelled"
    assert run.assistant_message_id is None


async def test_workflow_setting_keeps_existing_one_pass_web_planner(
    research_db, monkeypatch, research_request, models
):
    monkeypatch.setattr(settings, "research_executor", "workflow")
    generic_query = "current API deprecation policy"
    planner = _structured_model(WebQueryPlan(queries=[generic_query]))
    judge = _structured_model(
        SeparatedEvidenceGrade(
            relevant_document_ids=["D0"], sufficient=False, freshness_covered=False
        )
    )
    structured = {WebQueryPlan: planner, SeparatedEvidenceGrade: judge}
    fast = models.fast_model
    fast.with_structured_output.side_effect = lambda schema, **_: structured[schema]
    fast.bind_tools.return_value.ainvoke = AsyncMock()

    async def answer(messages):
        prompt = messages[-1].content
        assert GUIDE_TEXT in prompt
        assert RECORD not in prompt
        yield AIMessageChunk(content="The guide identifies the recommended interface【S1】.")

    models.reasoning_model.bind.return_value.astream.side_effect = answer
    retriever = SimpleNamespace(
        retrieve=AsyncMock(return_value=[_document_chunk()]),
        retrieve_structure_chunks=AsyncMock(return_value=[]),
    )
    web = SimpleNamespace(search=AsyncMock(return_value=[]))
    service, _ = _build_service(research_db.bind, retriever, web)

    result = await service.run(**research_request)

    fast.bind_tools.return_value.ainvoke.assert_not_awaited()
    web.search.assert_awaited_once()
    assert any(query.endswith(generic_query) for query in web.search.await_args.kwargs["queries"])
    planner_prompt = planner.bind.return_value.ainvoke.await_args.args[0][-1].content
    assert API_NAME not in planner_prompt
    assert [citation["source_type"] for citation in result["citations"]] == ["document"]
