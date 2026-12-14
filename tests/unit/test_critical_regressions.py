"""Regression tests for end-to-end blockers found by the independent review."""

from __future__ import annotations

from typing import Any

import pytest
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel
from sqlalchemy import text

from app.agent.state import RAGState
from app.llm.structured import structured_output_with_retry
from app.retrieval.fusion import RRF, HybridRetriever


class _Answer(BaseModel):
    answer: str


class _FakeStructuredModel:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self.responses = responses
        self.calls = 0

    def bind(self, **_kwargs: Any) -> _FakeStructuredModel:
        return self

    async def ainvoke(self, _messages: Any) -> dict[str, Any]:
        response = self.responses[self.calls]
        self.calls += 1
        return response


class _FakeModel:
    def __init__(self, structured: _FakeStructuredModel) -> None:
        self.structured = structured

    def with_structured_output(self, *_args: Any, **_kwargs: Any) -> _FakeStructuredModel:
        return self.structured


def _response(parsed: _Answer | None, *, content: str = "{}") -> dict[str, Any]:
    return {
        "raw": AIMessage(
            content=content,
            response_metadata={"finish_reason": "stop", "model_name": "fake-model"},
            usage_metadata={"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
        ),
        "parsed": parsed,
        "parsing_error": None if parsed is not None else ValueError("invalid JSON"),
    }


@pytest.mark.asyncio
async def test_structured_output_uses_langchain_parsed_envelope() -> None:
    structured = _FakeStructuredModel([_response(_Answer(answer="grounded"))])

    parsed, metadata = await structured_output_with_retry(
        _FakeModel(structured),  # type: ignore[arg-type]
        _Answer,
        [HumanMessage(content="question")],
        max_tokens=128,
    )

    assert parsed.answer == "grounded"
    assert structured.calls == 1
    assert metadata["finish_reason"] == "stop"
    assert metadata["token_usage"] == {
        "input_tokens": 5,
        "output_tokens": 2,
        "total_tokens": 7,
    }


@pytest.mark.asyncio
async def test_structured_output_retries_parsing_error_once() -> None:
    structured = _FakeStructuredModel([
        _response(None, content="not-json"),
        _response(_Answer(answer="repaired")),
    ])

    parsed, _ = await structured_output_with_retry(
        _FakeModel(structured),  # type: ignore[arg-type]
        _Answer,
        [HumanMessage(content="question")],
        max_tokens=128,
    )

    assert parsed.answer == "repaired"
    assert structured.calls == 2


@pytest.mark.asyncio
async def test_rag_state_preserves_run_id() -> None:
    observed: list[str] = []

    async def capture(state: RAGState) -> dict:
        observed.append(state["run_id"])
        return {}

    builder = StateGraph(RAGState)
    builder.add_node("capture", capture)
    builder.add_edge(START, "capture")
    builder.add_edge("capture", END)

    result = await builder.compile().ainvoke({"run_id": "run-1"})

    assert observed == ["run-1"]
    assert result["run_id"] == "run-1"


@pytest.mark.asyncio
async def test_application_sqlite_connections_enforce_foreign_keys() -> None:
    from app.db.session import engine

    async with engine.connect() as connection:
        foreign_keys = await connection.scalar(text("PRAGMA foreign_keys"))
        busy_timeout = await connection.scalar(text("PRAGMA busy_timeout"))

    assert foreign_keys == 1
    assert busy_timeout == 30_000


def test_rrf_merges_query_coverage_from_dense_and_sparse() -> None:
    dense = Document(
        id="chunk-1", page_content="content",
        metadata={"chunk_id": "chunk-1", "query_matches": ["concept"]},
    )
    sparse = Document(
        id="chunk-1", page_content="content",
        metadata={"chunk_id": "chunk-1", "query_matches": ["derivation"]},
    )

    fused = RRF.fuse([dense], [sparse])

    assert fused[0].metadata["query_matches"] == ["concept", "derivation"]


@pytest.mark.asyncio
async def test_hybrid_candidate_cap_preserves_query_representatives(monkeypatch) -> None:
    # This test exercises the candidate budget, never local model inference.
    from app.core.config import settings

    monkeypatch.setattr(settings, "reranker_provider", "none")
    class FakeRetriever:
        def __init__(self, docs):
            self.docs = docs

        async def retrieve(self, **_kwargs):
            return self.docs

    dense_docs = [
        Document(
            id=f"dense-{index}", page_content=str(index),
            metadata={
                "chunk_id": f"dense-{index}",
                "query_matches": ["q1" if index < 4 else "q2"],
            },
        )
        for index in range(6)
    ]
    sparse_docs = [
        Document(
            id=f"sparse-{index}", page_content=str(index),
            metadata={"chunk_id": f"sparse-{index}", "query_matches": ["q3"]},
        )
        for index in range(6)
    ]
    retriever = HybridRetriever(
        dense_retriever=FakeRetriever(dense_docs),  # type: ignore[arg-type]
        sparse_retriever=FakeRetriever(sparse_docs),  # type: ignore[arg-type]
    )

    results = await retriever.retrieve(
        ["q1", "q2", "q3"], "partition", ["kb"],
        dense_top_k=2, sparse_top_k=2,
    )

    assert len(results) == 4
    matched = {query for doc in results for query in doc.metadata["query_matches"]}
    assert matched == {"q1", "q2", "q3"}
