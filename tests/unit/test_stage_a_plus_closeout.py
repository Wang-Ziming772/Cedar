"""A+ closeout regressions found by the first seven-question acceptance run."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import app.agent.nodes as agent_nodes
from app.agent.nodes import (
    _anchor_web_queries,
    make_generate_answer_node,
    make_insufficient_response_node,
    make_prepare_question_node,
)
from app.agent.routing import route_after_prepare
from app.agent.web_evidence import (
    classify_source_quality,
    merge_separated_evidence,
    official_domains_for_question,
    verified_first_party_urls_for_question,
)
from app.llm.ollama import OllamaIntentDecision
from app.llm.token_budget import TokenBudget


class _StaticRouter:
    def __init__(self, decision: OllamaIntentDecision) -> None:
        self.decision = decision

    async def classify(self, **_kwargs) -> OllamaIntentDecision:
        return self.decision


def _router_decision(
    *,
    question: str,
    intent: str = "knowledge_query",
    fresh: bool = False,
    requires_documents: bool = True,
    scope: str = "focused",
) -> OllamaIntentDecision:
    return OllamaIntentDecision(
        intent=intent,
        standalone_question=question,
        needs_fresh_information=fresh,
        requires_document_retrieval=requires_documents,
        retrieval_scope=scope,
        knowledge_policy="strict_sources",
        task_type="summary" if intent == "summary" else "analysis",
        answer_sections=[],
    )


@pytest.mark.asyncio
async def test_insufficient_response_preserves_retained_official_citation(
    monkeypatch,
) -> None:
    async def fake_markdown(_llm, messages, **_kwargs):
        assert "<retained_sources>" in messages[-1].content
        return "目前只能确认部分信息，其他细节证据不足。"

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    result = await make_insufficient_response_node(MagicMock())(
        {
            "original_question": "仅根据 DeepSeek 官方资料回答模型名称和价格。",
            "response_language": "zh-CN",
            "relevant_evidence": [
                {
                    "source_type": "web",
                    "title": "DeepSeek API 文档",
                    "url": "https://api-docs.deepseek.com/zh-cn/quick_start/pricing",
                    "content": "官方页面确认模型名称；当前片段不含完整价格表。",
                    "source_quality": "official",
                }
            ],
            "evidence_runtime_facts": {
                "web_search_performed": True,
                "total_doc": 0,
                "total_web": 5,
                "kept_doc": 0,
                "kept_web": 1,
                "kept_official": 1,
                "official_requirement_met": True,
                "freshness_covered": True,
            },
            "messages": [],
        }
    )

    assert "【S1】" in result["draft_answer"]
    assert result["citation_valid"] is True
    assert result["citations"] == [
        {
            "source_id": "S1",
            "source_type": "web",
            "title": "DeepSeek API 文档",
            "quote": "官方页面确认模型名称；当前片段不含完整价格表。",
            "document_id": None,
            "chunk_id": None,
            "page": None,
            "url": "https://api-docs.deepseek.com/zh-cn/quick_start/pricing",
            "published_at": None,
            "accessed_at": None,
        }
    ]


@pytest.mark.asyncio
async def test_answer_timeout_gets_one_bounded_degraded_retry(monkeypatch) -> None:
    calls: list[tuple[list, int]] = []

    async def fake_markdown(_llm, messages, *, max_tokens):
        calls.append((messages, max_tokens))
        if len(calls) == 1:
            raise TimeoutError("provider stream timed out")
        return "这是缩短上下文后的可靠回答【S1】"

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    result = await make_generate_answer_node(MagicMock(), TokenBudget())(
        {
            "standalone_question": "请详细介绍 Kimi K3。",
            "knowledge_policy": "strict_sources",
            "answer_detail": "detailed",
            "relevant_evidence": [
                {
                    "source_type": "web",
                    "title": "Kimi 官方说明",
                    "url": "https://kimi.com/model-k3",
                    "content": "Kimi K3 的官方技术说明。",
                    "source_quality": "official",
                }
            ],
        }
    )

    assert len(calls) == 2
    assert calls[1][1] < calls[0][1]
    assert "DEGRADED RETRY" in calls[1][0][0].content
    assert "failure_reason" not in result
    assert result["draft_answer"].startswith("这是缩短上下文后的可靠回答")
    assert result["trace"][0]["result"] == "success_degraded_retry"


def test_kimi_verified_github_org_satisfies_official_only_gate() -> None:
    question = "Use official sources only for Kimi K3."
    domains = official_domains_for_question(question)
    verified = verified_first_party_urls_for_question(question)
    quality = classify_source_quality(
        "https://github.com/MoonshotAI/Kimi-K3",
        official_domains=domains,
        verified_first_party_urls=verified,
    )
    lowercase_quality = classify_source_quality(
        "https://github.com/moonshotai/Kimi-K3",
        official_domains=domains,
        verified_first_party_urls=verified,
    )
    web = [
        {
            "source_type": "web",
            "url": "https://github.com/MoonshotAI/Kimi-K3",
            "snippet": "Kimi K3 official repository",
            "content": "Kimi K3 official repository",
            "query_matches": ["Kimi K3 official"],
            "provider_score": 0.9,
            "source_quality": quality,
        }
    ]

    retained, facts = merge_separated_evidence(
        [],
        web,
        grade=None,
        queries=["Kimi K3 official"],
        needs_fresh_information=True,
        official_required=True,
        provider_score_threshold=0.45,
        web_floor=1,
    )

    assert quality == "first_party_platform"
    assert lowercase_quality == "first_party_platform"
    assert retained == web
    assert facts.kept_official == 1
    assert facts.official_requirement_met is True


def test_explicit_official_url_is_anchored_in_web_queries() -> None:
    queries = _anchor_web_queries(
        ["DeepSeek V4 latest model"],
        "请仅根据 https://api-docs.deepseek.com/zh-cn/ 的官方资料回答。",
    )

    assert any("site:api-docs.deepseek.com" in query for query in queries)


@pytest.mark.asyncio
async def test_explicit_latest_word_overrides_a_router_false_negative() -> None:
    question = "请根据最新网络资料介绍 Kimi K3。"
    router = _StaticRouter(
        _router_decision(
            question=question,
            fresh=False,
            requires_documents=True,
            scope="document_wide",
        )
    )

    result = await make_prepare_question_node(
        MagicMock(), intent_router=router
    )(
        {
            "original_question": question,
            "retrieval_mode": "fallback",
            "source_lock": "none",
            "available_document_names": [],
            "messages": [],
        }
    )

    assert result["needs_fresh_information"] is True
    assert result["requires_document_retrieval"] is False
    assert route_after_prepare(result | {"retrieval_mode": "fallback"}) == (
        "plan_web_queries"
    )


@pytest.mark.asyncio
async def test_official_only_web_request_skips_unrelated_document_retrieval() -> None:
    question = "仅根据 Kimi 官方资料，列出 K3 的发布日期和模型定位。"
    router = _StaticRouter(
        _router_decision(
            question=question,
            intent="summary",
            fresh=False,
            requires_documents=True,
            scope="document_wide",
        )
    )

    result = await make_prepare_question_node(
        MagicMock(), intent_router=router
    )(
        {
            "original_question": question,
            "retrieval_mode": "hybrid",
            "source_lock": "none",
            "available_document_names": ["DSAP_AAAI2026.pdf"],
            "messages": [],
        }
    )

    assert result["requires_document_retrieval"] is False
    assert result["retrieval_scope"] == "none"
    assert result["web_search_required"] is True
    assert route_after_prepare(result | {"retrieval_mode": "hybrid"}) == (
        "plan_web_queries"
    )


@pytest.mark.asyncio
async def test_documents_mode_never_allows_official_web_guard_to_force_network() -> None:
    question = "仅根据 Kimi 官方资料，列出 K3 的发布日期。"
    router = _StaticRouter(
        _router_decision(
            question=question,
            fresh=False,
            requires_documents=True,
            scope="focused",
        )
    )

    result = await make_prepare_question_node(
        MagicMock(), intent_router=router
    )(
        {
            "original_question": question,
            "retrieval_mode": "documents",
            "source_lock": "none",
            "available_document_names": [],
            "messages": [],
        }
    )

    assert result["requires_document_retrieval"] is True
    assert result["web_search_required"] is False
    assert route_after_prepare(result | {"retrieval_mode": "documents"}) == (
        "plan_document_queries"
    )


@pytest.mark.asyncio
async def test_model_knowledge_supplement_uses_the_exact_fixed_label(
    monkeypatch,
) -> None:
    async def fake_markdown(*_args, **_kwargs):
        return (
            "## 文档内容\n\n文档支持的结论【S1】\n\n"
            "## 二、通俗理解（以下为模型知识补充，非文档内容）\n\n补充解释。"
        )

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    result = await make_generate_answer_node(MagicMock(), TokenBudget())(
        {
            "original_question": "先根据 DSAP 文档回答，再补充模型知识。",
            "standalone_question": "先根据 DSAP 文档回答，再补充模型知识。",
            "source_lock": "named_document",
            "target_document_names": ["DSAP_AAAI2026.pdf"],
            "retrieval_mode": "fallback",
            "allow_supplement": True,
            "knowledge_policy": "strict_sources",
            "relevant_evidence": [
                {
                    "source_type": "document",
                    "document_id": "dsap",
                    "title": "DSAP_AAAI2026.pdf",
                    "content": "文档支持的结论。",
                }
            ],
        }
    )

    assert "模型知识补充（非文档证据）" in result["draft_answer"]
