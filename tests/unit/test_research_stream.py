"""Independent output deadlines and idle startup, without real model calls."""

import asyncio

import pytest
from langchain_core.messages import AIMessageChunk

from app.agent import runtime
from app.agent.nodes import _sanitize_trace, make_generate_answer_node
from app.core.config import settings
from app.llm.streaming import (
    AnswerTimeoutError,
    answer_stream,
    generation_timings,
    stream_text_with_retry,
)
from app.llm.token_budget import TokenBudget

pytestmark = pytest.mark.asyncio


class SimulatedProvider:
    def __init__(self, mode: str):
        self.mode = mode
        self.calls = 0
        self.closed = 0

    def bind(self, **_kw):
        return self

    async def astream(self, _in):
        self.calls += 1
        try:
            if self.mode != "empty":
                yield AIMessageChunk(content="", additional_kwargs={"reasoning_content": "start"})
            if self.mode == "progress":
                for _ in range(4):
                    await asyncio.sleep(0.025)
                    yield AIMessageChunk(content="output")
                return
            if self.mode == "stalled":
                yield AIMessageChunk(content="partial")
            while True:
                await asyncio.sleep(0.01)
                # Usage-only metadata must never keep a stalled stream alive.
                yield AIMessageChunk(content="." if self.mode == "endless" else "")
        finally:
            self.closed += 1


async def test_progress_continues_past_first_deadline(monkeypatch):
    monkeypatch.setattr(settings, "deepseek_stage_timeout_seconds", 0.04)
    monkeypatch.setattr(settings, "deepseek_first_delta_timeout_seconds", 0.05)
    monkeypatch.setattr(settings, "deepseek_stream_idle_timeout_seconds", 0.3)
    provider = SimulatedProvider("progress")
    with answer_stream():
        chunks = [part async for part in stream_text_with_retry(provider, [], max_tokens=128)]
        times = generation_timings()
    assert len(chunks) == 4 and provider.calls == provider.closed == 1
    assert times["first_delta_ms"] <= times["first_answer_ms"]
    assert generation_timings() == {}


@pytest.mark.parametrize(
    "mode,phase",
    [
        ("empty", "first_delta"),
        ("stalled", "idle"),
        ("reasoning", "idle"),
        ("endless", "generation"),
    ],
)
async def test_no_duplicate_output_on_timeout(monkeypatch, mode, phase):
    monkeypatch.setattr(settings, "deepseek_first_delta_timeout_seconds", 0.06)
    monkeypatch.setattr(settings, "deepseek_stream_idle_timeout_seconds", 0.08)
    monkeypatch.setattr(settings, "deepseek_generation_timeout_seconds", 0.19)
    provider = SimulatedProvider(mode)
    with answer_stream(), pytest.raises(AnswerTimeoutError) as error:
        async for _ in stream_text_with_retry(provider, [], max_tokens=128):
            pass
    assert error.value.phase == phase
    assert provider.calls == provider.closed == 1


async def test_reasoning_alone_also_prevents_degraded_retry(monkeypatch):
    monkeypatch.setattr(settings, "deepseek_stream_idle_timeout_seconds", 0.04)
    provider = SimulatedProvider("reasoning")
    with answer_stream():
        outcome = await make_generate_answer_node(provider, TokenBudget())(
            {
                "standalone_question": "What did the paper measure?",
                "relevant_evidence": [{"content": "MRR", "source_type": "document"}],
            }
        )
    assert provider.calls == 1 and outcome["answer_timeout"] == "idle"
    trace = _sanitize_trace(outcome["trace"])[0]
    assert trace["result"] == "timeout_idle"
    assert "first_delta_ms" in trace and "first_answer_ms" not in trace


async def test_concurrent_first_access_builds_one_graph(monkeypatch):
    builds = []

    class Graph:
        async def ainvoke(self, state):
            return state

        async def astream(self, state):
            yield state

    def build_graph(**kwargs):
        builds.append(kwargs["checkpointer"])
        return Graph()

    monkeypatch.setattr(runtime, "build_graph", build_graph)
    monkeypatch.setattr(runtime, "HybridRetriever", object)
    monkeypatch.setattr(runtime, "WebSearchService", object)
    sentinel = object()
    lazy = runtime._LazyGraph(sentinel)
    assert not builds

    async def consume():
        return [entry async for entry in lazy.astream({"n": 2})]

    assert await asyncio.gather(lazy.ainvoke({"n": 1}), consume()) == [{"n": 1}, [{"n": 2}]]
    assert builds == [sentinel]
