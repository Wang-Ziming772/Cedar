"""Stage-5 regression tests for native answer streaming and citation isolation."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from langchain_core.messages import AIMessageChunk

import app.agent.graph as agent_graph
import app.agent.nodes as agent_nodes
from app.agent.nodes import make_extract_citations_node, make_generate_answer_node
from app.core.config import settings
from app.llm.streaming import stream_text_with_retry
from app.llm.token_budget import TokenBudget


class _ChunkModel:
    def __init__(self, attempts: list[list[str] | BaseException]) -> None:
        self.attempts = attempts
        self.calls = 0

    def bind(self, **_kwargs):
        return self

    async def astream(self, _messages):
        outcome = self.attempts[self.calls]
        self.calls += 1
        if isinstance(outcome, BaseException):
            raise outcome
        for text in outcome:
            yield AIMessageChunk(content=text)


@pytest.mark.asyncio
async def test_native_stream_preserves_provider_chunk_order_without_duplication() -> None:
    model = _ChunkModel([["first ", "second", " third"]])

    chunks = [
        chunk
        async for chunk in stream_text_with_retry(model, [], max_tokens=128)
    ]

    assert chunks == ["first ", "second", " third"]
    assert model.calls == 1


@pytest.mark.asyncio
async def test_native_stream_retries_only_before_visible_output(monkeypatch) -> None:
    model = _ChunkModel([
        httpx.ReadTimeout("before first token"),
        ["complete", " answer"],
    ])
    monkeypatch.setattr(settings, "deepseek_max_retries", 1)
    monkeypatch.setattr("app.llm.streaming.asyncio.sleep", lambda _delay: _no_wait())

    chunks = [
        chunk
        async for chunk in stream_text_with_retry(model, [], max_tokens=128)
    ]

    assert chunks == ["complete", " answer"]
    assert model.calls == 2


@pytest.mark.asyncio
async def test_native_stream_never_retries_after_visible_output(monkeypatch) -> None:
    class PartialFailureModel:
        def __init__(self) -> None:
            self.calls = 0

        def bind(self, **_kwargs):
            return self

        async def astream(self, _messages):
            self.calls += 1
            yield AIMessageChunk(content="visible")
            raise httpx.ReadTimeout("after first token")

    model = PartialFailureModel()
    monkeypatch.setattr(settings, "deepseek_max_retries", 3)
    chunks: list[str] = []

    with pytest.raises(httpx.ReadTimeout):
        async for chunk in stream_text_with_retry(model, [], max_tokens=128):
            chunks.append(chunk)

    assert chunks == ["visible"]
    assert model.calls == 1


async def _no_wait() -> None:
    return None


@pytest.mark.asyncio
async def test_native_stream_cancellation_reaches_provider_generator() -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class BlockingModel:
        def bind(self, **_kwargs):
            return self

        async def astream(self, _messages):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            yield AIMessageChunk(content="unreachable")

    async def consume() -> None:
        async for _chunk in stream_text_with_retry(
            BlockingModel(), [], max_tokens=128
        ):
            pass

    task = asyncio.create_task(consume())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_native_stream_stage_timeout_cancels_provider(monkeypatch) -> None:
    cancelled = asyncio.Event()

    class BlockingModel:
        def bind(self, **_kwargs):
            return self

        async def astream(self, _messages):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            yield AIMessageChunk(content="unreachable")

    monkeypatch.setattr(settings, "deepseek_stage_timeout_seconds", 0.01)
    with pytest.raises(TimeoutError):
        async for _chunk in stream_text_with_retry(
            BlockingModel(), [], max_tokens=128
        ):
            pass

    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_generate_collects_complete_native_stream_without_sse_sink(monkeypatch) -> None:
    model = _ChunkModel([["Complete ", "Markdown ", "answer"]])
    monkeypatch.setattr(agent_nodes, "stream_text_with_retry", stream_text_with_retry)

    result = await make_generate_answer_node(model, TokenBudget())({
        "standalone_question": "Explain the topic",
        "knowledge_policy": "model_primary",
        "relevant_evidence": [],
    })

    assert result["draft_answer"] == "Complete Markdown answer"
    assert "failure_reason" not in result


@pytest.mark.asyncio
async def test_inline_citations_are_resolved_after_body_is_complete(monkeypatch) -> None:
    sequence: list[str] = []

    async def fake_markdown(*_args, **_kwargs):
        sequence.append("body_complete")
        return "Grounded body【S1】"

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    state = {
        "standalone_question": "What does the document say?",
        "knowledge_policy": "strict_sources",
        "relevant_evidence": [
            {"content": "Source evidence", "source_type": "document"}
        ],
    }

    generated = await make_generate_answer_node(_ChunkModel([[]]), TokenBudget())(state)
    state.update(generated)
    cited = await make_extract_citations_node()(state)

    assert sequence == ["body_complete"]
    assert cited["citations"] == [{
        "source_id": "S1",
        "source_type": "document",
        "title": "",
        "quote": "Source evidence",
        "document_id": None,
        "chunk_id": None,
        "page": None,
        "url": None,
        "published_at": None,
        "accessed_at": None,
    }]


@pytest.mark.asyncio
async def test_inline_citation_resolver_rejects_out_of_range_marker() -> None:
    state = {
        "draft_answer": "Already streamed answer【S99】",
        "knowledge_policy": "strict_sources",
        "relevant_evidence": [
            {"content": "Source evidence", "source_type": "document"}
        ],
    }
    extracted = await make_extract_citations_node()(state)
    state.update(extracted)
    result = await agent_nodes.make_validate_citations_node(_ChunkModel([[]]))(state)

    assert extracted["citations"] == []
    assert extracted["trace"][0]["invalid_markers"] == 1
    assert result["citation_valid"] is False


@pytest.mark.asyncio
async def test_inline_citations_keep_first_use_order_and_trusted_metadata() -> None:
    state = {
        "draft_answer": "Web claim【S2】 and document claim【S1】【S2】",
        "knowledge_policy": "strict_sources",
        "relevant_evidence": [
            {
                "content": "Document source text",
                "source_type": "document",
                "title": "Technical guide",
                "document_id": "doc-1",
                "chunk_id": "chunk-1",
                "page": 7,
            },
            {
                "content": "Web source text",
                "source_type": "web",
                "title": "Release notes",
                "url": "https://example.test/release",
                "published_at": "2026-07-01",
                "accessed_at": "2026-07-29",
            },
        ],
    }

    extracted = await make_extract_citations_node()(state)
    state.update(extracted)
    validation = await agent_nodes.make_validate_citations_node(_ChunkModel([[]]))(state)

    assert [item["source_id"] for item in extracted["citations"]] == ["S2", "S1"]
    assert extracted["citations"][0]["url"] == "https://example.test/release"
    assert extracted["citations"][0]["quote"] == "Web source text"
    assert extracted["citations"][1]["document_id"] == "doc-1"
    assert extracted["citations"][1]["page"] == 7
    assert validation["citation_valid"] is True


@pytest.mark.asyncio
async def test_strict_sources_requires_at_least_one_inline_marker() -> None:
    state = {
        "draft_answer": "A source-specific answer without a marker.",
        "knowledge_policy": "strict_sources",
        "relevant_evidence": [
            {"content": "Source evidence", "source_type": "document"}
        ],
        "citations": [],
    }

    validation = await agent_nodes.make_validate_citations_node(_ChunkModel([[]]))(state)

    assert validation["citation_valid"] is False


def test_graph_uses_no_model_for_post_stream_citations(monkeypatch) -> None:
    fast_model = object()
    reasoning_model = object()
    factory = SimpleNamespace(
        fast_model=fast_model,
        reasoning_model=reasoning_model,
        intent_router=None,
    )
    captured: dict[str, bool] = {}
    original = agent_graph.make_extract_citations_node

    def capture():
        captured["called"] = True
        return original()

    monkeypatch.setattr(agent_graph.LLMFactory, "get_instance", lambda: factory)
    monkeypatch.setattr(agent_graph, "make_extract_citations_node", capture)

    agent_graph.build_graph(
        db_session_factory=MagicMock(),
        hybrid_retriever=MagicMock(),
        web_search_service=MagicMock(),
    )

    assert captured["called"] is True
