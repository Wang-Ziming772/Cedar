"""DeepSeek client construction follows the official OpenAI-compatible contract."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from langchain_core.messages import HumanMessage
from pydantic import SecretStr

from app.llm import deepseek
from app.llm.streaming import answer_stream, collected_reasoning, stream_text_with_retry


@pytest.mark.parametrize("thinking", [True, False])
def test_fast_and_reasoning_requests_use_flash(monkeypatch, thinking: bool) -> None:
    captured: dict[str, Any] = {}

    def fake_chat_openai(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(deepseek, "DeepSeekChat", fake_chat_openai)
    monkeypatch.setattr(deepseek.settings, "deepseek_model", "deepseek-flash")
    monkeypatch.setattr(deepseek.settings, "deepseek_reasoning_effort", "max")

    deepseek.build_deepseek(thinking=thinking)

    assert captured["model"] == "deepseek-flash"
    assert captured["extra_body"]["thinking"] == {"type": "enabled" if thinking else "disabled"}
    if thinking:
        assert captured["reasoning_effort"] == "max"
        assert "reasoning_effort" not in captured["extra_body"]
    else:
        assert "reasoning_effort" not in captured
        assert "temperature" in captured


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", [None, "low", "high", "max"])
async def test_sdk_stream_sends_effort_and_keeps_reasoning_separate(monkeypatch, effort):
    monkeypatch.setattr(deepseek.settings, "deepseek_api_key", SecretStr("test-key"))
    monkeypatch.setattr(deepseek.settings, "deepseek_base_url", "https://test.invalid/v1")
    monkeypatch.setattr(deepseek.settings, "deepseek_reasoning_effort", "max")

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["thinking"] == {"type": "enabled"}
        assert payload["reasoning_effort"] == (effort or "max") and payload["stream"]
        frames = []
        for delta in (
            {"role": "assistant", "reasoning_content": "Compare "},
            {"reasoning_content": "sources.", "content": "## "},
            {"content": "Answer"},
        ):
            frame = {
                "id": "mock", "object": "chat.completion.chunk", "created": 1,
                "model": "deepseek-flash", "choices": [{"index": 0, "delta": delta}],
            }
            frames.append("data: " + json.dumps(frame) + "\n\n")
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              text="".join(frames) + "data: [DONE]\n\n")

    events = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = deepseek.build_deepseek(thinking=True, http_async_client=client)
        with answer_stream(
            lambda kind, text: events.append((kind, text)), reasoning_effort=effort,
        ):
            body = [part async for part in stream_text_with_retry(
                model, [HumanMessage(content="Hello")], max_tokens=512
            )]
            assert collected_reasoning() == "Compare sources."
        assert model.reasoning_effort == "max"
    assert "".join(body) == "## Answer"
    assert events == [("reasoning", "Compare "), ("reasoning", "sources.")]
    assert collected_reasoning() is None
