"""Stage D contracts for the user-visible three-mode strategy."""

from __future__ import annotations

import pytest

from app.agent.nodes import (
    _answer_depth_instruction,
    _ensure_research_disclosures,
    _mode_profile_instruction,
    make_context_response_node,
    make_insufficient_response_node,
)
from app.agent.routing import route_after_grade, route_after_merge
from app.agent.web_evidence import EvidenceRuntimeFacts
from app.core.config import settings


@pytest.mark.parametrize(
    ("mode", "required_fragments"),
    [
        (
            "documents",
            (
                "selected document evidence is the complete factual boundary",
                "Do not add facts from model memory",
                "document gaps",
            ),
        ),
        (
            "fallback",
            (
                "ask for consent before adding model knowledge",
                "general or external context",
                "cautions and actions",
            ),
        ),
        (
            "hybrid",
            (
                "actively verify",
                "consensus and conflicts",
                "limitations",
                "lower the strength of conclusions",
            ),
        ),
    ],
)
def test_active_mode_profile_drives_generation_contract(
    monkeypatch,
    mode: str,
    required_fragments: tuple[str, ...],
) -> None:
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)

    instruction = _mode_profile_instruction({"retrieval_mode": mode})

    for fragment in required_fragments:
        assert fragment in instruction


def test_stage_d_depth_increases_from_left_to_right(monkeypatch) -> None:
    from app.agent.mode_strategy import resolve_answer_detail

    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)

    assert resolve_answer_detail("documents", "standard") == "standard"
    assert resolve_answer_detail("fallback", "standard") == "detailed"
    assert resolve_answer_detail("hybrid", "standard") == "exhaustive"


def test_mode_depth_does_not_turn_greetings_into_long_reports(monkeypatch) -> None:
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)

    instruction = _answer_depth_instruction(
        {
            "retrieval_mode": "hybrid",
            "answer_detail": "standard",
            "intent": "chitchat",
        }
    )

    assert "ANSWER DEPTH: Standard" in instruction


def test_fallback_document_gap_requires_consent_in_v2_but_legacy_is_unchanged(
    monkeypatch,
) -> None:
    state = {
        "retrieval_mode": "fallback",
        "knowledge_policy": "strict_sources",
        "evidence_sufficient": False,
        "needs_fresh_information": False,
        "web_search_required": False,
        "document_retrieval_round": settings.max_retrieval_rounds,
        "rewrite_count": settings.max_rewrites,
        "allow_supplement": False,
    }

    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)
    assert route_after_grade(state) == "insufficient_response"  # type: ignore[arg-type]

    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", False)
    assert route_after_grade(state) == "decide_web_search"  # type: ignore[arg-type]


def test_fallback_current_document_request_may_search_without_supplement_consent(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)
    state = {
        "retrieval_mode": "fallback",
        "knowledge_policy": "strict_sources",
        "evidence_sufficient": False,
        "needs_fresh_information": True,
        "web_search_required": True,
        "document_retrieval_round": settings.max_retrieval_rounds,
        "rewrite_count": settings.max_rewrites,
        "allow_supplement": False,
    }

    assert route_after_grade(state) == "decide_web_search"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_documents_gap_never_calls_a_model_or_offers_external_supplement(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)

    class ModelMustNotRun:
        async def ainvoke(self, *_args, **_kwargs):  # pragma: no cover - guard rail
            raise AssertionError("documents mode must not use model facts")

    result = await make_insufficient_response_node(ModelMustNotRun())(
        {
            "run_id": "run-documents",
            "original_question": "仅根据所选文档说明尚未覆盖的结论",
            "standalone_question": "仅根据所选文档说明尚未覆盖的结论",
            "retrieval_mode": "documents",
            "knowledge_policy": "strict_sources",
            "source_lock": "none",
            "relevant_evidence": [],
            "document_evidence": [],
            "response_language": "zh-CN",
        }
    )

    assert "本轮检索" in result["draft_answer"]
    assert "不会使用网络或模型知识补充" in result["draft_answer"]
    assert result["supplement_request"] is None


@pytest.mark.asyncio
async def test_fallback_ordinary_document_gap_returns_consent_without_model_or_web(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)

    class ModelMustNotRun:
        async def ainvoke(self, *_args, **_kwargs):  # pragma: no cover - guard rail
            raise AssertionError("consent must precede model supplementation")

    result = await make_insufficient_response_node(ModelMustNotRun())(
        {
            "run_id": "run-fallback",
            "original_question": "根据知识库比较两种方案",
            "standalone_question": "根据知识库比较两种方案",
            "retrieval_mode": "fallback",
            "knowledge_policy": "strict_sources",
            "source_lock": "none",
            "allow_supplement": False,
            "needs_fresh_information": False,
            "web_search_required": False,
            "available_document_names": ["方案说明.pdf"],
            "response_language": "zh-CN",
        }
    )

    assert "是否允许使用模型知识补充" in result["draft_answer"]
    assert "网络资料" not in result["draft_answer"]
    assert result["supplement_request"] == {
        "status": "required",
        "source_run_id": "run-fallback",
        "original_question": "根据知识库比较两种方案",
        "target_document_names": ["方案说明.pdf"],
    }


def test_research_mode_deterministically_discloses_conflict_and_limits(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)
    facts = EvidenceRuntimeFacts(
        web_search_performed=True,
        total_doc=2,
        total_web=3,
        kept_doc=2,
        kept_web=2,
        kept_official=1,
        official_requirement_met=True,
        freshness_covered=True,
        evidence_conflict=True,
    )

    answer = _ensure_research_disclosures(
        "## 结论\n\n现有证据支持一个初步判断。",
        {"retrieval_mode": "hybrid", "response_language": "zh-CN"},
        facts,
    )

    assert "### 共识与冲突" in answer
    assert "存在冲突" in answer
    assert "### 研究限制" in answer
    assert "降低结论强度" in answer


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["documents", "hybrid"])
async def test_old_fallback_supplement_cannot_cross_a_new_mode_boundary(
    monkeypatch,
    mode: str,
) -> None:
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)

    class ModelMustNotRun:
        async def ainvoke(self, *_args, **_kwargs):  # pragma: no cover - guard rail
            raise AssertionError("cross-mode supplement must not call a model")

    result = await make_context_response_node(ModelMustNotRun())(
        {
            "original_question": "允许",
            "retrieval_mode": mode,
            "context_action": "supplement",
            "context_source_answer": "文档证据不足，是否允许模型知识补充？",
            "context_source_citations": [],
            "context_source_retrieval_mode": "fallback",
            "context_supplement_request": {
                "status": "reserved",
                "original_question": "解释文档没有覆盖的背景",
                "target_document_names": ["报告.pdf"],
            },
            "response_language": "zh-CN",
        }
    )

    assert "当前模式" in result["draft_answer"]
    assert "模型知识补充（非文档证据）" not in result["draft_answer"]
    assert result["citations"] == []
    assert result["supplement_request"] is None


@pytest.mark.asyncio
async def test_documents_transform_rejects_a_prior_hybrid_answer(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)

    class ModelMustNotRun:
        async def ainvoke(self, *_args, **_kwargs):  # pragma: no cover - guard rail
            raise AssertionError("documents mode must not reuse hybrid facts")

    result = await make_context_response_node(ModelMustNotRun())(
        {
            "original_question": "翻译上一段",
            "retrieval_mode": "documents",
            "context_action": "translate",
            "context_source_answer": "网页核验结论【S2】",
            "context_source_citations": [
                {
                    "source_id": "S2",
                    "source_type": "web",
                    "title": "External source",
                    "quote": "External claim",
                }
            ],
            "context_source_retrieval_mode": "hybrid",
            "context_supplement_request": None,
            "response_language": "zh-CN",
        }
    )

    assert "仅文档模式" in result["draft_answer"]
    assert result["citations"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current_mode", "source_mode", "source_citations", "expected"),
    [
        ("hybrid", "fallback", [], "研究模式"),
        ("documents", None, [], "来源边界无法确认"),
    ],
)
async def test_strict_modes_reject_context_from_an_incompatible_or_unknown_mode(
    monkeypatch,
    current_mode: str,
    source_mode: str | None,
    source_citations: list[dict],
    expected: str,
) -> None:
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)

    class ModelMustNotRun:
        async def ainvoke(self, *_args, **_kwargs):  # pragma: no cover - guard rail
            raise AssertionError("incompatible context must not call a model")

    result = await make_context_response_node(ModelMustNotRun())(
        {
            "original_question": "压缩上一段",
            "retrieval_mode": current_mode,
            "context_action": "transform",
            "context_source_answer": "上一轮可能包含未经当前模式核验的事实。",
            "context_source_citations": source_citations,
            "context_source_retrieval_mode": source_mode,
            "context_supplement_request": None,
            "response_language": "zh-CN",
        }
    )

    assert expected in result["draft_answer"]
    assert result["citations"] == []


def test_research_zero_evidence_never_routes_to_model_primary_answer(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)

    assert route_after_merge(
        {
            "retrieval_mode": "hybrid",
            "knowledge_policy": "model_primary",
            "evidence_sufficient": False,
            "relevant_evidence": [],
        }
    ) == "insufficient_response"  # type: ignore[arg-type]


def test_research_partial_evidence_still_produces_a_limited_synthesis(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)

    assert route_after_merge(
        {
            "retrieval_mode": "hybrid",
            "knowledge_policy": "model_primary",
            "evidence_sufficient": False,
            "relevant_evidence": [{"source_type": "document", "content": "partial"}],
        }
    ) == "generate_answer"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_research_zero_evidence_returns_a_deterministic_gap_without_model(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)

    class ModelMustNotRun:
        async def ainvoke(self, *_args, **_kwargs):  # pragma: no cover - guard rail
            raise AssertionError("zero-evidence research must not call a model")

    result = await make_insufficient_response_node(ModelMustNotRun())(
        {
            "run_id": "run-research-empty",
            "original_question": "研究这个主题",
            "standalone_question": "研究这个主题",
            "retrieval_mode": "hybrid",
            "knowledge_policy": "model_primary",
            "source_lock": "none",
            "relevant_evidence": [],
            "document_evidence": [],
            "web_evidence": [],
            "evidence_runtime_facts": {
                "web_search_performed": True,
                "web_search_failed": True,
                "kept_doc": 0,
                "kept_web": 0,
            },
            "response_language": "zh-CN",
        }
    )

    assert "没有保留到足以支撑回答的文档或网页证据" in result["draft_answer"]
    assert "不会退回模型知识直接作答" in result["draft_answer"]
    assert result["citations"] == []
