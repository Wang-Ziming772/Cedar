"""Release-safety contracts for the staged three-mode strategy rollout."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from app.agent import mode_strategy
from app.agent.nodes import (
    _answer_depth_instruction,
    _apply_request_guards,
    _apply_work_mode_policy,
    make_decide_web_search_node,
    make_generate_answer_node,
    make_plan_document_queries_node,
    make_prepare_question_node,
)
from app.agent.routing import (
    route_after_grade,
    route_after_prepare,
    route_after_retrieve,
)
from app.core.config import settings
from app.llm.token_budget import TokenBudget


def _replace_profile(monkeypatch, mode: str, **changes: object) -> None:
    profiles = {
        name: mode_strategy.mode_profile(name)
        for name in ("documents", "fallback", "hybrid")
    }
    profiles[mode] = replace(profiles[mode], **changes)
    monkeypatch.setattr(mode_strategy, "_MODE_PROFILES", profiles)


@pytest.mark.parametrize(
    ("requested", "available", "expected_status", "expected_active", "expected_fallback"),
    [
        (False, False, "legacy", False, None),
        (True, False, "legacy_fallback", False, "legacy"),
        (True, True, "v2", True, None),
    ],
)
def test_mode_strategy_runtime_is_fail_safe(
    requested: bool,
    available: bool,
    expected_status: str,
    expected_active: bool,
    expected_fallback: str | None,
) -> None:
    """A missing V2 implementation must resolve to a healthy legacy path."""
    from app.agent.mode_strategy import mode_strategy_runtime

    detail = mode_strategy_runtime(requested=requested, available=available)

    assert detail["status"] == expected_status
    assert detail["active"] is expected_active
    assert detail["fallback"] == expected_fallback
    assert detail["healthy"] is True
    assert detail["required"] is False


@pytest.mark.parametrize(
    ("mode", "answer_scope", "source_policy", "web_policy", "model_policy"),
    [
        (
            "documents",
            "focused",
            "document_bound",
            "never",
            "reasoning_only",
        ),
        (
            "fallback",
            "complete",
            "claim_routed",
            "gap_or_freshness",
            "stable_and_reasoning",
        ),
        (
            "hybrid",
            "research",
            "document_anchored_synthesis",
            "active_verification",
            "research_synthesis",
        ),
    ],
)
def test_mode_profiles_define_complete_product_semantics(
    mode: str,
    answer_scope: str,
    source_policy: str,
    web_policy: str,
    model_policy: str,
) -> None:
    """A missing or swapped profile field would break the single policy source."""
    from app.agent.mode_strategy import mode_profile

    profile = mode_profile(mode)

    assert profile.mode == mode
    assert profile.answer_scope == answer_scope
    assert profile.source_policy == source_policy
    assert profile.web_policy == web_policy
    assert profile.model_knowledge_policy == model_policy
    assert 0.0 <= profile.minimum_document_ratio <= 1.0
    assert profile.answer_structure


def test_mode_profile_lookup_rejects_unknown_persisted_value() -> None:
    """A corrupt or unsupported persisted mode must not silently choose a policy."""
    from app.agent.mode_strategy import mode_profile

    with pytest.raises(ValueError, match="Unsupported retrieval mode"):
        mode_profile("unknown")


def test_mode_profile_validation_rejects_missing_mode() -> None:
    """A partial registry must fail before it can become the runtime default."""
    from app.agent.mode_strategy import mode_profile, validate_mode_profiles

    profiles = {"documents": mode_profile("documents")}

    with pytest.raises(ValueError, match="exactly"):
        validate_mode_profiles(profiles)


def test_mode_profile_validation_rejects_invalid_document_ratio() -> None:
    """An impossible context ratio must be rejected at the policy boundary."""
    from app.agent.mode_strategy import mode_profile, validate_mode_profiles

    profiles = {
        mode: mode_profile(mode)
        for mode in ("documents", "fallback", "hybrid")
    }
    profiles["fallback"] = replace(
        profiles["fallback"],
        minimum_document_ratio=1.1,
    )

    with pytest.raises(ValueError, match="minimum_document_ratio"):
        validate_mode_profiles(profiles)


def test_active_mode_profile_follows_the_reversible_gate() -> None:
    """Disabling the gate must remove the profile path without changing data."""
    from app.agent.mode_strategy import active_mode_profile, mode_profile

    assert active_mode_profile("fallback", requested=False) is None
    assert active_mode_profile("fallback", requested=True) == mode_profile("fallback")


def test_stage_b_reports_profiles_available_but_disabled_by_default() -> None:
    """Stage B availability must not implicitly activate the new path."""
    from app.agent.mode_strategy import mode_strategy_runtime

    disabled = mode_strategy_runtime(requested=False)
    enabled = mode_strategy_runtime(requested=True)

    assert disabled["status"] == "legacy"
    assert disabled["available"] is True
    assert disabled["active"] is False
    assert enabled["status"] == "v2"
    assert enabled["active"] is True


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("documents", (True, "focused", "strict_sources")),
        ("fallback", (False, "none", "model_primary")),
        ("hybrid", (True, "focused", "model_primary")),
    ],
)
def test_current_mode_policy_baseline(
    mode: str,
    expected: tuple[bool, str, str],
) -> None:
    """Each persisted mode must retain its approved Stage A policy boundary."""
    result = _apply_work_mode_policy(
        retrieval_mode=mode,
        intent="knowledge_query",
        requires_retrieval=False,
        retrieval_scope="none",
        knowledge_policy="model_primary",
        task_type="analysis",
    )

    assert result == expected


@pytest.mark.parametrize(
    ("state", "expected_route"),
    [
        (
            {
                "intent": "knowledge_query",
                "requires_document_retrieval": False,
                "needs_fresh_information": False,
                "retrieval_mode": "fallback",
            },
            "direct_response",
        ),
        (
            {
                "intent": "knowledge_query",
                "requires_document_retrieval": False,
                "needs_fresh_information": True,
                "retrieval_mode": "fallback",
            },
            "plan_web_queries",
        ),
        (
            {
                "intent": "knowledge_query",
                "requires_document_retrieval": True,
                "needs_fresh_information": False,
                "retrieval_mode": "documents",
            },
            "plan_document_queries",
        ),
    ],
)
def test_current_prepare_route_baseline(
    state: dict[str, object],
    expected_route: str,
) -> None:
    """Stable, fresh, and source-bound requests must keep distinct exits."""
    assert route_after_prepare(state) == expected_route  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "has_documents", "expected_route"),
    [
        ("解释向量数据库的基本原理", True, "plan_document_queries"),
        ("解释向量数据库的基本原理", False, "direct_response"),
        ("只使用公开资料解释向量数据库的基本原理", True, "plan_web_queries"),
    ],
)
async def test_smart_mode_probes_the_selected_corpus_for_general_questions(
    question, has_documents, expected_route,
):
    result = _apply_request_guards(
        question,
        retrieval_mode="fallback", source_lock="none", needs_fresh_information=False,
        requires_document_retrieval=False, retrieval_scope="none", knowledge_policy="model_primary",
        has_documents=has_documents,
    )
    fresh, required, scope, policy, web_required = result
    state = {
        "original_question": question,
        "standalone_question": question,
        "retrieval_mode": "fallback",
        "intent": "knowledge_query",
        "knowledge_base_ids": ["selected"] if has_documents else [],
        "requires_document_retrieval": required,
        "retrieval_scope": scope,
        "knowledge_policy": policy,
        "needs_fresh_information": fresh,
        "web_search_required": web_required,
        "answer_sections": ["核心概念", "示例", "局限"],
    }
    assert route_after_prepare(state) == expected_route
    if expected_route == "plan_document_queries":
        plan = await make_plan_document_queries_node(MagicMock())(state)
        assert plan["document_queries"] == [question]


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("documents", (True, "focused", "strict_sources")),
        ("fallback", (False, "none", "model_primary")),
        ("hybrid", (True, "focused", "model_primary")),
    ],
)
def test_profile_policy_retains_core_legacy_source_routing(
    monkeypatch,
    mode: str,
    expected: tuple[bool, str, str],
) -> None:
    """Stage D retains the proven top-level retrieval boundaries."""
    results = []
    for enabled in (False, True):
        monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", enabled)
        results.append(
            _apply_work_mode_policy(
                retrieval_mode=mode,
                intent="knowledge_query",
                requires_retrieval=False,
                retrieval_scope="none",
                knowledge_policy="model_primary",
                task_type="analysis",
            )
        )

    assert results == [expected, expected]


def test_enabled_work_mode_policy_reads_profile_compatibility(monkeypatch) -> None:
    """Changing the active profile must affect policy without touching legacy mode."""
    _replace_profile(
        monkeypatch,
        "fallback",
        require_document_retrieval=True,
        minimum_retrieval_scope="focused",
        forced_knowledge_policy="strict_sources",
        allow_model_primary_direct=False,
    )

    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", False)
    legacy = _apply_work_mode_policy(
        retrieval_mode="fallback",
        intent="knowledge_query",
        requires_retrieval=False,
        retrieval_scope="none",
        knowledge_policy="model_primary",
        task_type="analysis",
    )
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)
    profiled = _apply_work_mode_policy(
        retrieval_mode="fallback",
        intent="knowledge_query",
        requires_retrieval=False,
        retrieval_scope="none",
        knowledge_policy="model_primary",
        task_type="analysis",
    )

    assert legacy == (False, "none", "model_primary")
    assert profiled == (True, "focused", "strict_sources")


def test_prepare_route_reads_active_profile_web_freshness_policy(monkeypatch) -> None:
    """An active profile must be able to suppress web routing without changing legacy."""
    _replace_profile(monkeypatch, "fallback", web_for_freshness=False)
    state = {
        "intent": "knowledge_query",
        "requires_document_retrieval": False,
        "needs_fresh_information": True,
        "retrieval_mode": "fallback",
    }

    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", False)
    assert route_after_prepare(state) == "plan_web_queries"  # type: ignore[arg-type]
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)
    assert route_after_prepare(state) == "direct_response"  # type: ignore[arg-type]


def test_retrieve_route_reads_active_profile_post_document_policy(monkeypatch) -> None:
    """Post-document web verification must come from the active profile."""
    _replace_profile(monkeypatch, "hybrid", web_after_document_retrieval=False)
    state = {"retrieval_mode": "hybrid"}

    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", False)
    assert route_after_retrieve(state) == "plan_web_queries"  # type: ignore[arg-type]
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)
    assert route_after_retrieve(state) == "grade_document_evidence"  # type: ignore[arg-type]


def test_grade_route_reads_active_profile_document_gap_policy(monkeypatch) -> None:
    """A profile that forbids gap search must exit safely after retries are exhausted."""
    _replace_profile(monkeypatch, "fallback", web_on_document_gap=False)
    state = {
        "retrieval_mode": "fallback",
        "knowledge_policy": "strict_sources",
        "evidence_sufficient": False,
        "needs_fresh_information": False,
        "document_retrieval_round": settings.max_retrieval_rounds,
        "rewrite_count": settings.max_rewrites,
    }

    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", False)
    assert route_after_grade(state) == "decide_web_search"  # type: ignore[arg-type]
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)
    assert route_after_grade(state) == "insufficient_response"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_decide_web_node_reads_active_profile_web_policy(monkeypatch) -> None:
    """The web-decision node must not retain a second raw mode policy table."""
    _replace_profile(
        monkeypatch,
        "fallback",
        web_on_document_gap=False,
        web_for_freshness=False,
    )
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)
    node = make_decide_web_search_node()

    result = await node(
        {
            "retrieval_mode": "fallback",
            "evidence_sufficient": False,
            "needs_fresh_information": True,
        }
    )

    assert result["web_attempted"] is False


@pytest.mark.parametrize(
    ("mode", "detail", "expected"),
    [
        ("documents", "standard", "standard"),
        ("fallback", "standard", "detailed"),
        ("fallback", "exhaustive", "exhaustive"),
        ("hybrid", "standard", "exhaustive"),
        ("hybrid", "detailed", "exhaustive"),
    ],
)
def test_stage_d_profiles_apply_increasing_answer_depth(
    mode: str,
    detail: str,
    expected: str,
) -> None:
    """Legacy preserves user depth while Stage D increases it left to right."""
    from app.agent.mode_strategy import resolve_answer_detail

    assert resolve_answer_detail(mode, detail, requested=False) == detail
    assert resolve_answer_detail(mode, detail, requested=True) == expected


def test_answer_depth_instruction_reads_active_profile_floor(monkeypatch) -> None:
    """An active profile floor must affect the real generation instruction."""
    _replace_profile(monkeypatch, "fallback", answer_detail_floor="detailed")
    state = {"retrieval_mode": "fallback", "answer_detail": "standard"}

    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", False)
    assert "ANSWER DEPTH: Standard" in _answer_depth_instruction(state)  # type: ignore[arg-type]
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)
    assert "ANSWER DEPTH: Detailed" in _answer_depth_instruction(state)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_generate_answer_uses_active_profile_document_ratio(monkeypatch) -> None:
    """Mixed-source context must use the selected mode profile's ratio."""
    _replace_profile(monkeypatch, "fallback", minimum_document_ratio=0.75)
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)

    async def fake_markdown(*_args, **_kwargs):
        return "Profile-aware answer"

    monkeypatch.setattr("app.agent.nodes._generate_markdown", fake_markdown)
    evidence = [
        {
            "source_type": "document",
            "document_id": "doc-1",
            "content": "document evidence " * 20,
        },
        *[
            {
                "source_type": "web",
                "url": f"https://source-{index}.example/page",
                "content": "web evidence " * 20,
            }
            for index in range(3)
        ],
    ]

    result = await make_generate_answer_node(MagicMock(), TokenBudget())(
        {
            "standalone_question": "Compare the supplied evidence",
            "retrieval_mode": "fallback",
            "knowledge_policy": "model_primary",
            "relevant_evidence": evidence,
        }
    )

    selected = result["relevant_evidence"]
    document_tokens = sum(
        TokenBudget.count_tokens(item["content"])
        for item in selected
        if item["source_type"] == "document"
    )
    total_tokens = sum(TokenBudget.count_tokens(item["content"]) for item in selected)
    assert total_tokens > 0
    assert document_tokens / total_tokens >= 0.75


@pytest.mark.asyncio
async def test_prepare_question_records_active_mode_profile(monkeypatch) -> None:
    """Operators must be able to identify the active profile without user content."""
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)
    node = make_prepare_question_node(MagicMock())

    result = await node(
        {
            "original_question": "解释向量数据库的基本原理",
            "retrieval_mode": "fallback",
            "available_document_names": [],
        }
    )

    assert result["mode_profile"] == "fallback"
    assert result["mode_strategy"] == "v2"
    assert result["trace"][0]["mode_profile"] == "fallback"
    assert result["trace"][0]["mode_strategy"] == "v2"
