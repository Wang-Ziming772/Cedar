"""Regression coverage for context-only follow-up requests."""

from __future__ import annotations

import pytest

import app.agent.nodes as nodes_module
from app.agent.context_fast_path import classify_context_action
from app.agent.nodes import make_context_response_node, make_prepare_question_node
from app.agent.routing import route_after_prepare
from app.core.config import settings


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("不要重新检索，把刚才的结论压缩成 Markdown 表格。", "transform"),
        ("把上面的回答改写成五条要点。", "transform"),
        ("翻译上一段为英文。", "translate"),
        ("继续展开第二点。", "continue"),
    ],
)
def test_prior_answer_operations_use_the_context_fast_path(
    message: str,
    expected: str,
) -> None:
    """Removing a supported operation must make this classification fail."""
    assert classify_context_action(
        message,
        has_prior_answer=True,
        pending_supplement=False,
        explicit_continuation=False,
    ) == expected


@pytest.mark.parametrize(
    "message",
    [
        "允许",
        "我允许你使用模型自身知识进行补充",
        "同意补充",
        "可以补充模型知识",
        "补充这部分知识",
        "请继续补充原问题",
        "用模型知识补充吧",
        "允许补充模型知识，不要联网",
    ],
)
def test_consent_uses_fast_path_only_when_a_supplement_is_pending(message: str) -> None:
    assert classify_context_action(
        message,
        has_prior_answer=True,
        pending_supplement=True,
        explicit_continuation=False,
    ) == "supplement"

    assert classify_context_action(
        message,
        has_prior_answer=True,
        pending_supplement=False,
        explicit_continuation=False,
    ) is None


def test_frontend_continuation_metadata_confirms_a_supplement() -> None:
    assert classify_context_action(
        "继续原问题",
        has_prior_answer=True,
        pending_supplement=True,
        explicit_continuation=True,
    ) == "supplement"


@pytest.mark.parametrize(
    "message",
    [
        "请联网搜索后翻译上一段。",
        "请重新检索并补充最新官方资料。",
    ],
)
def test_full_path_signals_override_every_context_fast_path_action(
    message: str,
) -> None:
    assert classify_context_action(
        message,
        has_prior_answer=True,
        pending_supplement=True,
        explicit_continuation=True,
    ) is None


@pytest.mark.parametrize(
    "message",
    [
        "请继续展开上一条回答中的核心方法，重点解释各组成模块之间的数据流和协作关系。",
        "继续解释上一条结论背后的因果机制和实现原理。",
        "Expand the previous answer with the component data flow and causal mechanism.",
    ],
)
def test_continuation_requiring_new_analytical_claims_uses_full_rag_path(
    message: str,
) -> None:
    """A continuation may restate prior text, but must retrieve before adding claims."""
    assert classify_context_action(
        message,
        has_prior_answer=True,
        pending_supplement=False,
        explicit_continuation=False,
    ) is None


@pytest.mark.parametrize(
    "message",
    [
        "请重新检索并补充最新官方资料。",
        "请联网查一下这个结论现在是否仍然成立。",
        "不要重新检索，把刚才的结论与最新官方资料合并成表格。",
        "改为根据 Another_Report.pdf 重新回答。",
        "量子纠错的基本原理是什么？",
    ],
)
def test_new_facts_and_new_topics_stay_on_the_full_path(message: str) -> None:
    assert classify_context_action(
        message,
        has_prior_answer=True,
        pending_supplement=False,
        explicit_continuation=False,
    ) is None


def test_fast_path_requires_a_prior_assistant_answer() -> None:
    assert classify_context_action(
        "翻译上一段为英文。",
        has_prior_answer=False,
        pending_supplement=False,
        explicit_continuation=False,
    ) is None


@pytest.mark.asyncio
async def test_prepare_question_short_circuits_the_intent_router_for_context_action() -> None:
    class RouterThatMustNotRun:
        async def classify(self, **_kwargs):
            raise AssertionError("context operations must not invoke the intent router")

    prepared = await make_prepare_question_node(
        None,  # type: ignore[arg-type]
        intent_router=RouterThatMustNotRun(),  # type: ignore[arg-type]
    )({
        "original_question": "把刚才的回答压缩成表格。",
        "retrieval_mode": "hybrid",
        "context_action": "transform",
        "context_source_answer": "Prior answer",
        "messages": [],
    })

    assert prepared["requires_document_retrieval"] is False
    assert prepared["needs_fresh_information"] is False
    assert prepared["trace"][0]["strategy"] == "context_fast_path"
    assert route_after_prepare(
        prepared | {"retrieval_mode": "hybrid", "context_action": "transform"}
    ) == "context_response"


@pytest.mark.asyncio
async def test_context_response_transforms_prior_answer_and_reuses_only_retained_citations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict = {}

    async def fake_generate(_model, messages, *, max_tokens):
        captured["prompt"] = messages[-1].content
        captured["max_tokens"] = max_tokens
        return "| 项目 | 结论 |\n|---|---|\n| 方法 | 已核验【S1】 |"

    monkeypatch.setattr(nodes_module, "_generate_markdown", fake_generate)
    node = make_context_response_node(object())  # type: ignore[arg-type]
    result = await node({
        "original_question": "不要重新检索，改成表格。",
        "context_action": "transform",
        "context_source_answer": "方法已经核验【S1】，成本尚未核验【S2】。",
        "context_source_citations": [
            {
                "source_id": "S1",
                "source_type": "document",
                "title": "A.pdf",
                "quote": "Trusted method evidence from the previous retrieval.",
            },
            {"source_id": "S2", "source_type": "web", "title": "B", "quote": "B"},
        ],
        "context_supplement_request": None,
        "messages": [],
        "response_language": "zh-CN",
    })

    assert "方法已经核验" in captured["prompt"]
    assert "Trusted method evidence from the previous retrieval" in captured["prompt"]
    assert result["draft_answer"].startswith("| 项目")
    assert [item["source_id"] for item in result["citations"]] == ["S1"]
    assert result["citation_valid"] is True
    assert result["trace"][0]["node"] == "context_response"


@pytest.mark.asyncio
async def test_context_response_preserves_non_contiguous_source_ids_without_rebinding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_generate(_model, _messages, *, max_tokens):
        return "只保留后一条结论【S7】。"

    monkeypatch.setattr(nodes_module, "_generate_markdown", fake_generate)
    result = await make_context_response_node(object())({  # type: ignore[arg-type]
        "original_question": "只保留后一条。",
        "context_action": "transform",
        "context_source_answer": "第一条【S2】，后一条【S7】。",
        "context_source_citations": [
            {"source_id": "S2", "source_type": "document", "title": "A.pdf", "quote": "A"},
            {"source_id": "S7", "source_type": "web", "title": "B", "quote": "B"},
        ],
        "context_supplement_request": None,
        "messages": [],
        "response_language": "zh-CN",
    })

    assert result["citations"] == [{
        "source_id": "S7",
        "source_type": "web",
        "title": "B",
        "quote": "B",
    }]


@pytest.mark.asyncio
async def test_context_response_removes_untrusted_inline_citation_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_generate(_model, _messages, *, max_tokens):
        return "保留可信结论【S2】，但不能伪造来源【S99】。"

    monkeypatch.setattr(nodes_module, "_generate_markdown", fake_generate)
    result = await make_context_response_node(object())({  # type: ignore[arg-type]
        "original_question": "压缩上一段。",
        "context_action": "transform",
        "context_source_answer": "可信结论【S2】。",
        "context_source_citations": [
            {"source_id": "S2", "source_type": "document", "title": "A.pdf", "quote": "A"},
        ],
        "context_supplement_request": None,
        "messages": [],
        "response_language": "zh-CN",
    })

    assert "【S2】" in result["draft_answer"]
    assert "S99" not in result["draft_answer"]
    assert [item["source_id"] for item in result["citations"]] == ["S2"]
    assert result["citation_valid"] is True


@pytest.mark.asyncio
async def test_translation_keeps_the_full_answer_token_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict = {}

    async def fake_generate(_model, _messages, *, max_tokens):
        captured["max_tokens"] = max_tokens
        return "Translated full answer."

    monkeypatch.setattr(nodes_module, "_generate_markdown", fake_generate)
    await make_context_response_node(object())({  # type: ignore[arg-type]
        "original_question": "翻译上一段为英文。",
        "context_action": "translate",
        "context_source_answer": "一段可能很长的完整回答。",
        "context_source_citations": [],
        "context_supplement_request": None,
        "messages": [],
        "response_language": "en",
    })

    assert captured["max_tokens"] == settings.max_answer_tokens


@pytest.mark.asyncio
async def test_supplement_response_uses_original_pending_question_without_retrieval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict = {}

    async def fake_generate(_model, messages, *, max_tokens):
        captured["prompt"] = messages[-1].content
        return "背景说明。"

    monkeypatch.setattr(nodes_module, "_generate_markdown", fake_generate)
    result = await make_context_response_node(object())({  # type: ignore[arg-type]
        "original_question": "允许",
        "context_action": "supplement",
        "context_source_answer": "是否允许补充？",
        "context_source_citations": [],
        "context_supplement_request": {
            "status": "required",
            "original_question": "面向本科生解释 DSAP 论文。",
            "target_document_names": ["DSAP_AAAI2026.pdf"],
        },
        "messages": [],
        "response_language": "zh-CN",
    })

    assert "面向本科生解释 DSAP 论文" in captured["prompt"]
    assert result["draft_answer"].startswith(
        "> **模型知识补充（非文档证据）**"
    )
    assert "背景说明。" in result["draft_answer"]
    assert result["citations"] == []
    assert result["supplement_request"] is None
