"""Tests for the optional local Ollama retrieval-policy router."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import HumanMessage
from pytest_httpx import HTTPXMock

from app.agent.nodes import make_prepare_question_node
from app.agent.routing import route_after_merge, route_after_prepare
from app.agent.schemas import IntentDecision
from app.llm.ollama import OllamaIntentRouter


@pytest.mark.asyncio
async def test_explicit_deepseek_routing_classifies_a_standalone_question(monkeypatch) -> None:
    question = "Compare two approaches to caching."
    decision = IntentDecision(
        intent="comparison", standalone_question=question, needs_fresh_information=False,
        requires_document_retrieval=False, retrieval_scope="none",
    )
    classify = AsyncMock(return_value=(decision, {}))
    monkeypatch.setattr("app.agent.nodes.structured_output_with_retry", classify)
    model = object()
    result = await make_prepare_question_node(model, classify_standalone_with_deepseek=True)(
        {"original_question": question, "messages": []}
    )
    classify.assert_awaited_once()
    assert classify.await_args.args[0] is model
    assert result["trace"][0]["strategy"] == "deepseek"


@pytest.mark.asyncio
async def test_ollama_router_disables_thinking_and_returns_policy(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        json={
            "message": {
                "content": json.dumps({
                    "intent": "comparison",
                    "standalone_question": "Compare the two uploaded API documents.",
                    "needs_fresh_information": False,
                    "requires_document_retrieval": True,
                    "retrieval_scope": "focused",
                    "knowledge_policy": "strict_sources",
                    "task_type": "comparison",
                    "answer_sections": ["conclusion", "differences", "trade-offs"],
                })
            }
        }
    )
    router = OllamaIntentRouter(
        base_url="http://ollama.test:11434",
        model="qwen3.5:9b-q4_K_M",
        timeout_seconds=5,
        context_tokens=4096,
        max_tokens=192,
        keep_alive="5m",
        temperature=0.35,
    )

    result = await router.classify(
        question="Compare the two documents.",
        history=[HumanMessage(content="We uploaded both documents.")],
        document_names=["DeepSeek API.pdf", "Qwen API.pdf"],
    )

    request = httpx_mock.get_request()
    assert request is not None
    payload = json.loads(request.content)
    assert request.url == "http://ollama.test:11434/api/chat"
    assert payload["model"] == "qwen3.5:9b-q4_K_M"
    assert payload["think"] is False
    assert payload["format"] == "json"
    assert payload["options"]["num_ctx"] == 4096
    assert payload["options"]["num_predict"] == 192
    assert payload["options"]["temperature"] == 0.35
    assert result.intent == "comparison"
    assert result.requires_document_retrieval is True
    assert result.knowledge_policy == "strict_sources"
    assert result.task_type == "comparison"
    assert result.answer_sections == ["conclusion", "differences", "trade-offs"]


@pytest.mark.asyncio
async def test_general_teaching_request_uses_model_primary_policy(
    httpx_mock: HTTPXMock,
) -> None:
    httpx_mock.add_response(json={"message": {"content": json.dumps({
        "intent": "knowledge_query",
        "standalone_question": "详细解释 CNN 的数学原理",
        "needs_fresh_information": False,
        "requires_document_retrieval": False,
        "retrieval_scope": "none",
        "knowledge_policy": "model_primary",
    }, ensure_ascii=False)}})
    router = OllamaIntentRouter(base_url="http://ollama.test:11434")

    result = await router.classify(
        question="详细解释 CNN 的数学原理",
        history=[],
        document_names=["unrelated.pdf"],
    )

    assert result.requires_document_retrieval is False
    assert result.knowledge_policy == "model_primary"


@pytest.mark.asyncio
async def test_prepare_question_falls_back_when_ollama_is_unavailable() -> None:
    class UnavailableRouter:
        async def classify(self, **_kwargs):
            raise RuntimeError("local Ollama is offline")

    result = await make_prepare_question_node(
        object(),  # Not used for a standalone request.
        intent_router=UnavailableRouter(),  # type: ignore[arg-type]
    )({
        "original_question": "Hello",
        "messages": [],
        "available_document_names": [],
    })

    assert result["intent"] == "chitchat"
    assert result["requires_document_retrieval"] is False
    assert result["retrieval_scope"] == "none"
    assert result["trace"][0]["strategy"] == "ollama_fallback"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_retrieval", "expected_policy"),
    [
        ("documents", True, "strict_sources"),
        ("fallback", False, "model_primary"),
        ("hybrid", True, "model_primary"),
    ],
)
async def test_work_modes_have_distinct_backend_semantics(
    mode: str,
    expected_retrieval: bool,
    expected_policy: str,
) -> None:
    class GeneralKnowledgeRouter:
        async def classify(self, **_kwargs):
            from app.llm.ollama import OllamaIntentDecision

            return OllamaIntentDecision(
                intent="knowledge_query",
                standalone_question="Explain CNN mathematics",
                needs_fresh_information=False,
                requires_document_retrieval=False,
                retrieval_scope="none",
                knowledge_policy="model_primary",
            )

    result = await make_prepare_question_node(
        object(),
        intent_router=GeneralKnowledgeRouter(),  # type: ignore[arg-type]
    )({
        "original_question": "Explain CNN mathematics",
        "messages": [],
        "retrieval_mode": mode,
        "available_document_names": [],
    })

    assert result["requires_document_retrieval"] is expected_retrieval
    assert result["knowledge_policy"] == expected_policy
    assert result["retrieval_scope"] == ("focused" if expected_retrieval else "none")


@pytest.mark.asyncio
async def test_smart_assist_normalizes_overeager_teaching_retrieval() -> None:
    class OvereagerTeachingRouter:
        async def classify(self, **_kwargs):
            from app.llm.ollama import OllamaIntentDecision

            return OllamaIntentDecision(
                intent="knowledge_query",
                standalone_question="Explain CNN mathematics in detail",
                needs_fresh_information=False,
                requires_document_retrieval=True,
                retrieval_scope="focused",
                knowledge_policy="model_primary",
                task_type="pedagogical_explanation",
                answer_sections=["concepts", "mathematics", "examples"],
            )

    result = await make_prepare_question_node(
        object(),
        intent_router=OvereagerTeachingRouter(),  # type: ignore[arg-type]
    )({
        "original_question": "Explain CNN mathematics in detail",
        "messages": [],
        "retrieval_mode": "fallback",
        "available_document_names": ["unrelated-transformer-paper.pdf"],
    })

    assert result["requires_document_retrieval"] is False
    assert result["retrieval_scope"] == "none"
    assert result["knowledge_policy"] == "model_primary"
    assert result["task_type"] == "pedagogical_explanation"


def test_policy_skips_document_retrieval_for_general_question() -> None:
    assert route_after_prepare({
        "intent": "knowledge_query",
        "requires_document_retrieval": False,
    }) == "direct_response"


def test_document_wide_policy_keeps_document_path() -> None:
    assert route_after_prepare({
        "intent": "summary",
        "requires_document_retrieval": True,
        "retrieval_scope": "document_wide",
    }) == "plan_document_queries"


def test_current_general_question_can_search_web_without_documents() -> None:
    assert route_after_prepare({
        "intent": "knowledge_query",
        "requires_document_retrieval": False,
        "needs_fresh_information": True,
        "retrieval_mode": "fallback",
    }) == "plan_web_queries"


def test_model_primary_answer_is_not_blocked_by_partial_retrieval() -> None:
    assert route_after_merge({
        "evidence_sufficient": False,
        "knowledge_policy": "model_primary",
    }) == "generate_answer"


def test_strict_source_answer_still_requires_sufficient_evidence() -> None:
    assert route_after_merge({
        "evidence_sufficient": False,
        "knowledge_policy": "strict_sources",
    }) == "insufficient_response"
