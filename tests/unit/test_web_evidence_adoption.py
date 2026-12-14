"""Stage A regression coverage for adopting qualified web evidence."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from langchain_core.documents import Document as LangChainDocument

import app.agent.nodes as agent_nodes
from app.agent.nodes import make_grade_and_merge_evidence_node
from app.agent.schemas import SeparatedEvidenceGrade
from app.agent.web_evidence import (
    EvidenceRuntimeFacts,
    build_runtime_facts_block,
    build_separated_evidence_text,
    build_web_preview,
    classify_source_quality,
    detect_official_requirement,
    is_relevant_web_evidence,
    merge_separated_evidence,
    official_domains_for_question,
    sanitize_search_capability_claims,
)
from app.llm.token_budget import TokenBudget


def test_web_preview_prefers_query_relevant_snippet_over_page_prefix() -> None:
    evidence = {
        "source_type": "web",
        "url": "https://api-docs.deepseek.com/zh-cn/updates",
        "snippet": "DeepSeek V4-Flash 正式版现已发布。",
        "content": "导航菜单和无关页头" * 1000,
    }

    preview = build_web_preview(
        evidence,
        ["DeepSeek V4-Flash 正式版"],
        char_limit=120,
    )

    assert preview == "DeepSeek V4-Flash 正式版现已发布。"
    assert "导航菜单" not in preview


def test_web_preview_uses_a_query_hit_window_when_snippet_is_empty() -> None:
    evidence = {
        "source_type": "web",
        "url": "https://example.com/release",
        "snippet": "",
        "content": (
            "无关页头" * 200
            + "DeepSeek V4-Flash 正式版支持 Responses API。"
            + "无关页尾" * 200
        ),
    }

    preview = build_web_preview(
        evidence,
        ["DeepSeek V4-Flash 正式版"],
        char_limit=140,
    )

    assert "DeepSeek V4-Flash 正式版支持 Responses API" in preview
    assert not preview.startswith("无关页头")
    assert len(preview) <= 140


def test_answer_context_uses_the_same_relevant_preview_as_web_grading() -> None:
    evidence = {
        "source_type": "web",
        "url": "https://api-docs.deepseek.com/zh-cn/updates",
        "snippet": "DeepSeek V4-Flash 正式版已经发布，并支持新的调用参数。",
        "content": "导航、页脚和无关正文。" * 1000,
    }

    bounded = agent_nodes._cap_web_evidence_for_context(
        [evidence],
        web_content_char_limit=120,
        queries=["DeepSeek V4-Flash 正式版"],
    )

    assert bounded[0]["content"] == evidence["snippet"]
    assert "导航、页脚" not in bounded[0]["content"]


def test_web_relevance_requires_a_valid_url_and_nonempty_preview() -> None:
    queries = ["DeepSeek V4-Flash 正式版"]
    invalid_url = {
        "url": "not-a-url",
        "snippet": "DeepSeek V4-Flash 正式版",
        "provider_score": 0.99,
    }
    empty_text = {
        "url": "https://example.com/empty",
        "snippet": "",
        "content": "",
        "provider_score": 0.99,
    }
    query_match = {
        "url": "https://example.com/release",
        "snippet": "DeepSeek V4-Flash 正式版",
        "provider_score": 0.1,
        "query_matches": queries,
    }

    assert not is_relevant_web_evidence(
        invalid_url, queries, provider_score_threshold=0.45
    )
    assert not is_relevant_web_evidence(
        empty_text, queries, provider_score_threshold=0.45
    )
    assert is_relevant_web_evidence(
        query_match, queries, provider_score_threshold=0.45
    )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://deepseek.com/news", "official"),
        ("https://api-docs.deepseek.com/zh-cn/updates", "official"),
        ("https://deepseek.com.evil.test/fake", "unknown"),
        ("https://www.reuters.com/technology/deepseek", "reputable_third_party"),
        ("https://github.com/deepseek-ai/DeepSeek-V3", "first_party_platform"),
        ("https://github.com/random-user/deepseek", "unknown"),
        ("not-a-url", "unknown"),
    ],
)
def test_source_quality_uses_hostname_boundaries_and_verified_platform_paths(
    url: str,
    expected: str,
) -> None:
    assert classify_source_quality(
        url,
        official_domains={"deepseek.com", "api-docs.deepseek.com"},
        verified_first_party_urls={"https://github.com/deepseek-ai"},
    ) == expected


@pytest.mark.parametrize(
    "question",
    [
        "请只使用 DeepSeek 官方来源回答",
        "仅根据官网和官方文档说明",
        "Use official sources only for this answer",
    ],
)
def test_explicit_official_only_request_is_detected(question: str) -> None:
    assert detect_official_requirement(question)


def test_general_preference_for_reliable_sources_is_not_official_only() -> None:
    assert not detect_official_requirement("尽量找一些可靠资料介绍 DeepSeek")


def test_deepseek_question_resolves_only_versioned_official_domains() -> None:
    assert official_domains_for_question("DeepSeek V4-Flash 正式版进展") == {
        "deepseek.com",
        "api-docs.deepseek.com",
    }
    assert official_domains_for_question("一个未识别公司的正式版") == set()


def test_separated_evidence_text_uses_source_scoped_ids() -> None:
    text = build_separated_evidence_text(
        [
            {"source_type": "document", "title": "Local", "content": "doc"},
        ],
        [
            {
                "source_type": "web",
                "title": "Release",
                "url": "https://deepseek.com/release",
                "snippet": "official release",
                "content": "official release",
            },
        ],
        queries=["official release"],
        web_char_limit=2000,
    )

    assert "[D0] (document) Local" in text
    assert "[W0] (web) Release" in text
    assert "[0]" not in text


def test_pdf_evidence_preserves_distinct_passages_and_page_caps(monkeypatch) -> None:
    query = "document encoder"
    web = [
        {
            "source_type": "web", "url": "https://example.com/paper.pdf",
            "span_id": span_id, "page": page, "content": text, "query_matches": [query],
        }
        for span_id, page, text in (
            ("p2-a", 2, "General method."),
            ("p4-a", 4, "Only the query encoder was trained."),
            ("p4-b", 4, "The document index was kept fixed."),
        )
    ]
    monkeypatch.setattr(agent_nodes.settings, "max_chunks_per_webpage", 1)
    monkeypatch.setattr(agent_nodes.settings, "max_chunks_per_web_domain", 3)
    retained, facts = merge_separated_evidence(
        [], web,
        grade=SeparatedEvidenceGrade(
            relevant_web_ids=["W0"], sufficient=False, freshness_covered=True,
        ),
        queries=[query], needs_fresh_information=False, official_required=False,
        provider_score_threshold=0.45, web_floor=3,
    )
    assert facts.kept_web == 3
    selected, _ = TokenBudget.fit_evidence_within_budget(
        question=query, ranked_evidence=retained, system_prompt="", max_context_tokens=512,
    )
    assert [item["span_id"] for item in selected] == ["p2-a", "p4-a"]
    assert 'type="web" page="4"' in TokenBudget.build_context_block(selected)


def test_separated_merge_keeps_the_web_floor_and_validates_freshness() -> None:
    documents = [
        {
            "source_type": "document",
            "document_id": "doc-1",
            "content": "old preview information",
            "score": 0.99,
        }
    ]
    web = [
        {
            "source_type": "web",
            "url": f"https://deepseek.com/release-{index}",
            "published_at": datetime.now(UTC).date().isoformat(),
            "snippet": f"DeepSeek release {index}",
            "content": f"DeepSeek release {index}",
            "query_matches": ["DeepSeek latest release"],
            "provider_score": 0.9 - index / 10,
            "score": 0.9 - index / 10,
            "source_quality": "official",
        }
        for index in range(3)
    ]
    grade = SeparatedEvidenceGrade(
        relevant_document_ids=["D0"],
        relevant_web_ids=[],
        sufficient=True,
        freshness_covered=True,
        missing_information=[],
    )

    merged, facts = merge_separated_evidence(
        documents,
        web,
        grade=grade,
        queries=["DeepSeek latest release"],
        needs_fresh_information=True,
        official_required=True,
        provider_score_threshold=0.45,
        web_floor=2,
    )

    assert [item["source_type"] for item in merged].count("web") == 2
    assert facts == EvidenceRuntimeFacts(
        web_search_performed=True,
        total_doc=1,
        total_web=3,
        kept_doc=1,
        kept_web=2,
        kept_official=2,
        official_requirement_met=True,
        freshness_covered=True,
        evidence_conflict=False,
    )


def test_official_only_merge_retains_a_qualified_official_source() -> None:
    web = [
        {
            "source_type": "web",
            "url": "https://www.reuters.com/technology/deepseek",
            "snippet": "DeepSeek release coverage",
            "query_matches": ["DeepSeek release"],
            "provider_score": 0.95,
            "source_quality": "reputable_third_party",
        },
        {
            "source_type": "web",
            "url": "https://api-docs.deepseek.com/zh-cn/updates",
            "snippet": "DeepSeek release official update",
            "query_matches": ["DeepSeek release"],
            "provider_score": 0.5,
            "source_quality": "official",
        },
    ]

    merged, facts = merge_separated_evidence(
        [],
        web,
        grade=SeparatedEvidenceGrade(
            relevant_document_ids=[],
            relevant_web_ids=["W0"],
            sufficient=True,
            freshness_covered=True,
            missing_information=[],
        ),
        queries=["DeepSeek release"],
        needs_fresh_information=True,
        official_required=True,
        provider_score_threshold=0.45,
        web_floor=1,
    )

    assert any(item.get("source_quality") == "official" for item in merged)
    assert facts.official_requirement_met


def test_one_qualified_web_result_survives_a_two_item_floor() -> None:
    web = [{
        "source_type": "web",
        "url": "https://example.com/current",
        "snippet": "current release",
        "query_matches": ["current release"],
        "provider_score": 0.9,
    }]

    merged, facts = merge_separated_evidence(
        [],
        web,
        grade=None,
        queries=["current release"],
        needs_fresh_information=True,
        official_required=False,
        provider_score_threshold=0.45,
        web_floor=2,
    )

    assert len(merged) == 1
    assert facts.kept_web == 1


def test_separated_merge_does_not_inject_irrelevant_web_results() -> None:
    irrelevant = [
        {
            "source_type": "web",
            "url": "https://example.com/off-topic",
            "snippet": "unrelated sports result",
            "content": "unrelated sports result",
            "provider_score": 0.1,
            "query_matches": [],
            "source_quality": "unknown",
        }
    ]

    merged, facts = merge_separated_evidence(
        [],
        irrelevant,
        grade=SeparatedEvidenceGrade(
            relevant_document_ids=[],
            relevant_web_ids=[],
            sufficient=True,
            freshness_covered=True,
            missing_information=[],
        ),
        queries=["DeepSeek latest release"],
        needs_fresh_information=True,
        official_required=False,
        provider_score_threshold=0.45,
        web_floor=2,
    )

    assert merged == []
    assert facts.kept_web == 0
    assert not facts.freshness_covered


def test_token_budget_does_not_remove_the_requested_web_floor() -> None:
    evidence = [
        {
            "source_type": "document",
            "document_id": "doc-1",
            "content": "d" * 300,
            "score": 1.0,
        },
        {
            "source_type": "web",
            "url": "https://deepseek.com/one",
            "content": "w" * 100,
            "score": 0.9,
        },
        {
            "source_type": "web",
            "url": "https://deepseek.com/two",
            "content": "x" * 100,
            "score": 0.8,
        },
    ]

    selected, _ = TokenBudget.fit_evidence_within_budget(
        question="q",
        ranked_evidence=evidence,
        system_prompt="s",
        max_context_tokens=500,
        minimum_document_ratio=0.95,
        minimum_web_items=2,
    )

    assert [item["source_type"] for item in selected].count("web") == 2


@pytest.mark.asyncio
async def test_merge_node_uses_one_separated_grade_and_reports_retained_sources(
    monkeypatch,
) -> None:
    calls = []

    async def fake_structured(_llm, schema, messages, **_kwargs):
        calls.append((schema, messages))
        return (
            SeparatedEvidenceGrade(
                relevant_document_ids=["D0"],
                relevant_web_ids=["W0"],
                sufficient=True,
                freshness_covered=True,
                missing_information=[],
            ),
            {},
        )

    monkeypatch.setattr(agent_nodes, "structured_output_with_retry", fake_structured)
    node = make_grade_and_merge_evidence_node(MagicMock(), TokenBudget())
    result = await node(
        {
            "standalone_question": "DeepSeek latest official release",
            "original_question": "DeepSeek latest official release",
            "intent": "knowledge_query",
            "needs_fresh_information": True,
            "web_search_performed": True,
            "web_queries": ["DeepSeek latest official release"],
            "document_evidence": [
                {
                    "source_type": "document",
                    "document_id": "doc-1",
                    "content": "preview notes",
                    "score": 0.9,
                }
            ],
            "web_evidence": [
                {
                    "source_type": "web",
                    "title": "Official release",
                    "url": "https://deepseek.com/release",
                    "snippet": "DeepSeek latest official release",
                    "content": "DeepSeek latest official release",
                    "query_matches": ["DeepSeek latest official release"],
                    "provider_score": 0.9,
                    "score": 0.9,
                }
            ],
        }
    )

    assert len(calls) == 1
    assert calls[0][0] is SeparatedEvidenceGrade
    assert "[D0]" in calls[0][1][1].content
    assert "[W0]" in calls[0][1][1].content
    assert [item["source_type"] for item in result["relevant_evidence"]] == [
        "document",
        "web",
    ]
    assert result["evidence_runtime_facts"]["kept_web"] == 1
    assert result["evidence_runtime_facts"]["kept_official"] == 1


def test_runtime_facts_block_reports_search_without_qualified_official_source() -> None:
    block = build_runtime_facts_block(
        EvidenceRuntimeFacts(
            web_search_performed=True,
            total_doc=2,
            total_web=8,
            kept_doc=2,
            kept_web=1,
            kept_official=0,
            official_requirement_met=False,
            freshness_covered=True,
            evidence_conflict=False,
        )
    )

    assert "web_search_performed=true" in block
    assert "kept_web=1" in block
    assert "official_requirement_met=false" in block
    assert "已完成网络检索" in block
    assert "未找到符合要求的官方来源" in block


def test_runtime_notice_is_deterministic_for_an_unmet_official_requirement() -> None:
    facts = EvidenceRuntimeFacts(
        web_search_performed=True,
        total_doc=0,
        total_web=3,
        kept_doc=0,
        kept_web=1,
        kept_official=0,
        official_requirement_met=False,
        freshness_covered=True,
        evidence_conflict=False,
    )

    answer = agent_nodes._finalize_answer_runtime_claims(
        "下面是基于现有材料的有限结论。",
        facts,
        language="zh-CN",
    )

    assert answer.startswith("> **来源说明**")
    assert "未找到符合要求的官方来源" in answer


@pytest.mark.asyncio
async def test_web_search_failure_degrades_without_failing_the_whole_run(
    monkeypatch,
) -> None:
    class FailingSearch:
        async def search(self, **_kwargs):
            raise TimeoutError("provider timeout")

    monkeypatch.setattr(agent_nodes.settings, "web_search_enabled", True)
    node = agent_nodes.make_web_search_node(FailingSearch())
    result = await node({
        "web_queries": ["DeepSeek latest release"],
        "partition_id": "partition-1",
        "web_search_round": 0,
    })

    assert "failure_reason" not in result
    assert result["web_search_performed"] is True
    assert result["web_search_failed"] is True
    assert result["web_evidence"] == []
    assert result["trace"][0]["result"] == "failure"


def test_runtime_notice_reports_web_provider_failure_without_false_completion() -> None:
    facts = EvidenceRuntimeFacts(
        web_search_performed=True,
        total_doc=0,
        total_web=0,
        kept_doc=0,
        kept_web=0,
        kept_official=0,
        official_requirement_met=True,
        freshness_covered=False,
        evidence_conflict=False,
        web_search_failed=True,
    )

    answer = agent_nodes._finalize_answer_runtime_claims(
        "我无法实际执行网络搜索。",
        facts,
        language="zh-CN",
    )

    assert "网络检索尝试失败" in answer
    assert "已完成网络检索" not in answer
    assert "无法实际执行网络搜索" not in answer


@pytest.mark.parametrize(
    ("answer", "language", "expected"),
    [
        ("我无法实际执行网络搜索。", "zh-CN", "已完成网络检索"),
        ("当前没有联网检索工具。", "zh-CN", "已完成网络检索"),
        ("I cannot access the internet.", "en", "A web search was completed"),
    ],
)
def test_search_capability_denial_is_replaced_only_when_search_ran(
    answer: str,
    language: str,
    expected: str,
) -> None:
    facts = EvidenceRuntimeFacts(
        web_search_performed=True,
        total_doc=0,
        total_web=0,
        kept_doc=0,
        kept_web=0,
        kept_official=0,
        official_requirement_met=True,
        freshness_covered=False,
        evidence_conflict=False,
    )

    sanitized = sanitize_search_capability_claims(answer, facts, language=language)

    assert expected in sanitized
    assert "无法实际执行网络搜索" not in sanitized
    assert "cannot access the internet" not in sanitized.casefold()


def test_search_claim_sanitizer_leaves_answer_unchanged_when_search_did_not_run() -> None:
    answer = "当前没有联网检索工具。"
    facts = EvidenceRuntimeFacts(
        web_search_performed=False,
        total_doc=0,
        total_web=0,
        kept_doc=0,
        kept_web=0,
        kept_official=0,
        official_requirement_met=True,
        freshness_covered=False,
        evidence_conflict=False,
    )

    assert sanitize_search_capability_claims(answer, facts, language="zh-CN") == answer


def test_false_completed_search_claim_is_replaced_when_search_did_not_run() -> None:
    facts = EvidenceRuntimeFacts(
        web_search_performed=False,
        total_doc=2,
        total_web=0,
        kept_doc=2,
        kept_web=0,
        kept_official=0,
        official_requirement_met=True,
        freshness_covered=True,
        evidence_conflict=False,
    )

    sanitized = sanitize_search_capability_claims(
        "已完成网络检索，并采用了两个文档来源。",
        facts,
        language="zh-CN",
    )

    assert "已完成网络检索" not in sanitized
    assert "本次请求未执行网络检索" in sanitized


@pytest.mark.asyncio
async def test_generate_answer_preserves_the_web_floor_during_final_budget_fit(
    monkeypatch,
) -> None:
    calls = []

    class CapturingBudget(TokenBudget):
        def fit_evidence_within_budget(self, **kwargs):
            calls.append(kwargs)
            return kwargs["ranked_evidence"], 10

    async def fake_markdown(_llm, _messages, **_kwargs):
        return "Answer【S1】"

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    result = await agent_nodes.make_generate_answer_node(
        MagicMock(), CapturingBudget()
    )({
        "standalone_question": "DeepSeek latest release",
        "response_language": "en",
        "knowledge_policy": "model_primary",
        "relevant_evidence": [
            {
                "source_type": "web",
                "url": "https://deepseek.com/release",
                "content": "official release",
            }
        ],
        "evidence_runtime_facts": {
            "web_search_performed": True,
            "total_doc": 0,
            "total_web": 1,
            "kept_doc": 0,
            "kept_web": 1,
            "kept_official": 1,
            "official_requirement_met": True,
            "freshness_covered": True,
        },
    })

    assert result["draft_answer"] == "Answer【S1】"
    assert calls[0]["minimum_web_items"] == 1


@pytest.mark.asyncio
async def test_empty_web_search_result_still_emits_runtime_facts_in_trace(
    monkeypatch,
) -> None:
    calls = 0

    async def should_not_grade(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("empty evidence must not invoke the grader")

    monkeypatch.setattr(agent_nodes, "structured_output_with_retry", should_not_grade)
    result = await make_grade_and_merge_evidence_node(MagicMock(), TokenBudget())({
        "standalone_question": "DeepSeek latest release",
        "original_question": "DeepSeek latest release",
        "needs_fresh_information": True,
        "web_search_performed": True,
        "document_evidence": [],
        "web_evidence": [],
    })

    trace = result["trace"][0]
    assert calls == 0
    assert trace["web_search_performed"] is True
    assert trace["total_doc"] == 0
    assert trace["total_web"] == 0
    assert trace["kept_web"] == 0
    assert trace["freshness_covered"] is False


@pytest.mark.asyncio
async def test_documents_only_grading_records_zero_web_runtime_facts(
    monkeypatch,
) -> None:
    async def fake_structured(*_args, **_kwargs):
        return (
            agent_nodes.EvidenceGrade(
                relevant_evidence_ids=["0"],
                sufficient=True,
                freshness_covered=True,
                missing_information=[],
            ),
            {},
        )

    monkeypatch.setattr(agent_nodes, "structured_output_with_retry", fake_structured)
    result = await agent_nodes.make_grade_document_evidence_node(MagicMock())({
        "standalone_question": "Summarize the document",
        "intent": "summary",
        "document_evidence": [
            {"source_type": "document", "content": "document facts", "score": 0.9}
        ],
        "needs_fresh_information": False,
    })

    facts = result["evidence_runtime_facts"]
    assert facts["total_doc"] == 1
    assert facts["kept_doc"] == 1
    assert facts["total_web"] == 0
    assert facts["kept_web"] == 0
    assert facts["web_search_performed"] is False


@pytest.mark.asyncio
async def test_document_grade_sufficiency_follows_the_explicit_grade_verdict(
    monkeypatch,
) -> None:
    calls = 0

    async def alternating_boolean_without_a_reported_gap(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return (
            agent_nodes.EvidenceGrade(
                relevant_evidence_ids=["0"],
                sufficient=bool(calls % 2),
                freshness_covered=True,
                missing_information=[],
            ),
            {},
        )

    monkeypatch.setattr(
        agent_nodes,
        "structured_output_with_retry",
        alternating_boolean_without_a_reported_gap,
    )
    state = {
        "standalone_question": "Summarize this document",
        "intent": "summary",
        "document_evidence": [
            {"source_type": "document", "content": "document facts", "score": 0.9}
        ],
        "needs_fresh_information": False,
    }

    first = await agent_nodes.make_grade_document_evidence_node(MagicMock())(state)
    second = await agent_nodes.make_grade_document_evidence_node(MagicMock())(state)
    third = await agent_nodes.make_grade_document_evidence_node(MagicMock())(state)

    assert first["evidence_sufficient"] is True
    assert second["evidence_sufficient"] is False
    assert third["evidence_sufficient"] is True


@pytest.mark.asyncio
async def test_document_grade_never_overrides_an_explicit_insufficiency_verdict(
    monkeypatch,
) -> None:
    async def insufficient_grade(*_args, **_kwargs):
        return (
            agent_nodes.EvidenceGrade(
                relevant_evidence_ids=["0"],
                sufficient=False,
                freshness_covered=True,
                missing_information=["The requested result is not covered."],
            ),
            {},
        )

    monkeypatch.setattr(agent_nodes, "structured_output_with_retry", insufficient_grade)
    result = await agent_nodes.make_grade_document_evidence_node(MagicMock())({
        "standalone_question": "Summarize this document",
        "intent": "summary",
        "document_evidence": [
            {
                "source_type": "document",
                "content": "Only the introduction is available.",
                "score": 0.9,
            }
        ],
        "needs_fresh_information": False,
    })

    assert result["evidence_sufficient"] is False


@pytest.mark.asyncio
async def test_document_grade_respects_a_false_sufficiency_verdict_without_gap_text(
    monkeypatch,
) -> None:
    async def insufficient_grade(*_args, **_kwargs):
        return (
            agent_nodes.EvidenceGrade(
                relevant_evidence_ids=["0"],
                sufficient=False,
                freshness_covered=True,
                missing_information=[],
            ),
            {},
        )

    monkeypatch.setattr(agent_nodes, "structured_output_with_retry", insufficient_grade)
    result = await agent_nodes.make_grade_document_evidence_node(MagicMock())({
        "standalone_question": "Summarize this document",
        "intent": "summary",
        "document_evidence": [
            {"source_type": "document", "content": "Partial evidence", "score": 0.9}
        ],
        "needs_fresh_information": False,
    })

    assert result["evidence_sufficient"] is False


@pytest.mark.asyncio
async def test_hybrid_merge_fetches_current_document_neighbors_for_document_wide_answer(
    monkeypatch,
) -> None:
    async def grade_selected_document(*_args, **_kwargs):
        return (
            SeparatedEvidenceGrade(
                relevant_document_ids=["D0"],
                relevant_web_ids=[],
                sufficient=True,
                freshness_covered=True,
                missing_information=[],
            ),
            {},
        )

    class StructureRetriever:
        calls: list[dict] = []

        async def retrieve_structure_chunks(self, **kwargs):
            self.calls.append(kwargs)
            return [
                LangChainDocument(
                    page_content="Adjacent context",
                    metadata={
                        "document_id": "doc-one", "chunk_id": "chunk-5",
                        "chunk_index": 5, "section": "Method",
                    },
                ),
                LangChainDocument(
                    page_content="Result table",
                    metadata={
                        "document_id": "doc-one", "chunk_id": "chunk-12",
                        "chunk_index": 12, "section": "Results",
                    },
                ),
            ]

    monkeypatch.setattr(agent_nodes, "structured_output_with_retry", grade_selected_document)
    retriever = StructureRetriever()
    result = await make_grade_and_merge_evidence_node(
        MagicMock(), TokenBudget(), retriever
    )({
        "standalone_question": "Explain the named paper",
        "original_question": "Explain the named paper",
        "intent": "summary",
        "retrieval_scope": "document_wide",
        "source_lock": "named_document",
        "partition_id": "partition-1",
        "knowledge_base_ids": ["kb-one"],
        "web_queries": [],
        "document_evidence": [{
            "source_type": "document", "document_id": "doc-one",
            "chunk_id": "chunk-4", "chunk_index": 4, "section": "Method",
            "content": "Selected evidence", "score": 0.9,
        }],
        "web_evidence": [],
        "needs_fresh_information": False,
    })

    assert retriever.calls[0]["document_ids"] == ["doc-one"]
    assert [item["chunk_id"] for item in result["relevant_evidence"]] == [
        "chunk-4", "chunk-5",
    ]
    assert result["trace"][0]["structure_coverage_added"] == 1


def test_separated_grade_conflict_flag_enters_the_runtime_ledger() -> None:
    merged, facts = merge_separated_evidence(
        [{"source_type": "document", "content": "version A", "score": 0.9}],
        [{
            "source_type": "web",
            "url": "https://example.com/version-b",
            "snippet": "version B",
            "query_matches": ["version"],
            "provider_score": 0.9,
        }],
        grade=SeparatedEvidenceGrade(
            relevant_document_ids=["D0"],
            relevant_web_ids=["W0"],
            sufficient=False,
            freshness_covered=True,
            missing_information=[],
            evidence_conflict=True,
        ),
        queries=["version"],
        needs_fresh_information=True,
        official_required=False,
        provider_score_threshold=0.45,
        web_floor=1,
    )

    assert len(merged) == 2
    assert facts.evidence_conflict


@pytest.mark.asyncio
async def test_generate_answer_receives_runtime_facts_and_sanitizes_false_denial(
    monkeypatch,
) -> None:
    captured = []

    async def fake_markdown(_llm, messages, **_kwargs):
        captured.extend(messages)
        return "我无法实际执行网络搜索。"

    monkeypatch.setattr(agent_nodes, "_generate_markdown", fake_markdown)
    result = await agent_nodes.make_generate_answer_node(MagicMock(), TokenBudget())(
        {
            "standalone_question": "DeepSeek 最新进展",
            "response_language": "zh-CN",
            "knowledge_policy": "model_primary",
            "relevant_evidence": [],
            "evidence_runtime_facts": {
                "web_search_performed": True,
                "total_doc": 0,
                "total_web": 8,
                "kept_doc": 0,
                "kept_web": 0,
                "kept_official": 0,
                "official_requirement_met": True,
                "freshness_covered": False,
                "evidence_conflict": False,
            },
        }
    )

    assert "<retrieval_runtime_facts>" in captured[1].content
    assert "web_search_performed=true" in captured[1].content
    assert "已完成网络检索" in result["draft_answer"]
