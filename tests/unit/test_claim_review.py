"""Positive and adversarial controls for claim-level citations."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage

from app.agent.claim_review import review_answer, split_claims
from app.agent.nodes import (
    make_extract_citations_node,
    make_repair_answer_node,
    make_validate_citations_node,
)
from app.verification.facts import check_fragment, extract_values, frame


@pytest.mark.parametrize(
    ("claim", "source", "status", "reason"),
    [
        ("默认超时 60 秒", "默认超时 30 秒。", "conflict", "value"),
        ("默认超时 30,000 毫秒", "默认超时 30 秒。", "supported", "quantity"),
        ("超时 30 ms", "超时 30 s", "conflict", "value"),
        ("增加 5 个百分点", "提高了 5%", "insufficient", "missing_value"),
        ("缓存占用内存 1 GB", "缓存占用内存 1 GiB", "conflict", "value"),
        ("内存 25 MB", "内存 25 秒", "conflict", "unit"),
        ("模型 A 准确率 85%", "模型 B 准确率 85%", "insufficient", "different_objects"),
        ("A 模型得分 85", "B 模型得分 85", "insufficient", "different_objects"),
        ("Qwen3-8B 得分 78", "Qwen3-0.6B 得分 78", "insufficient", "different_objects"),
        ("v1.2+beta 默认启用", "v1.2-beta 默认启用", "insufficient", "different_versions"),
        ("默认启用缓存", "下一版将默认启用缓存", "conflict", "effective_date"),
        ("默认启用缓存", "默认关闭缓存", "conflict", "polarity"),
        ("已支持 C++", "尚未支持 C++", "conflict", "polarity"),
        ("所有模型准确率提高", "单次实验准确率提高", "insufficient", "overgeneralized"),
        ("准确率下降", "准确率提高", "conflict", "direction"),
        ("模型 A 在测试集得分 8", "模型 A 在训练集得分 8", "insufficient", "different_splits"),
        (
            "BERT-Large 在 NQ 的 MRR@10 为 0.358",
            "BERT-Large 在 NQ 的 MRR@100 为 0.358",
            "insufficient",
            "different_metrics",
        ),
        ("默认连接超时 30 秒", "默认读取超时 30 秒", "insufficient", "different_field"),
        ("MRR@10 是 35.8%", "MRR@10 = 0.358", "supported", "quantity"),
        ("已读范围未找到结果", "仅在开发集进行测试", "unchecked", "qualified"),
    ],
)
def test_fact_guard(claim, source, status, reason):
    out = check_fragment(claim, source)
    assert (out.status, out.reason) == (status, reason)


def test_preserve_identifier_boundaries():
    assert extract_values("表 1 第 9 页 v1.0.2，BERT-Large，MS MARCO MRR@10") == ()
    assert frame("Model A").objects == frame("A 模型").objects
    assert frame("v2.2").versions != frame("v2.3").versions


def evidence(text, ident=1):
    return {
        "source_type": "document",
        "content": text,
        "document_id": f"doc{ident}",
        "title": "manual",
        "page": 3,
        "span_id": f"span{ident}",
        "parse_build_id": "frozen",
    }


def test_grouped_markers_and_text_boundaries():
    checks = split_claims(
        "第一句。默认超时 30 秒。【S1、S2】 [S3] 下一句。\n"
        "\x60\x60\x60js\n50 s [S1]\n\x60\x60\x60\n"
        "\x60v1.2 [S2]\x60\n1. 运行延迟 5 ms [S2]"
    )
    assert [c.source_ids for c in checks] == [("S1", "S2", "S3"), ("S2",)]
    assert checks[0].text == "默认超时 30 秒"
    assert checks[1].text == "运行延迟 5 ms"


async def test_graph_withdraws_only_the_false_claim_even_with_valid_markers():
    llm = MagicMock()
    state = {
        "draft_answer": "这个设置很重要。默认超时 60 秒【S1】。缓存占用内存 1 MB【S2】。",
        "knowledge_policy": "strict_sources",
        "relevant_evidence": [
            evidence("说明。\n默认超时 30 秒。"),
            evidence("缓存占用内存 1 MB。", 2),
        ],
    }
    state.update(await make_extract_citations_node()(state))
    state.update(await make_validate_citations_node(llm)(state))
    assert state["citation_valid"] is False
    assert [item["status"] for item in state["fact_checks"]] == ["conflict", "supported"]
    where = state["fact_checks"][0]["references"][0]
    assert where["document_id"] == "doc1" and where["page"] == 3
    assert where["quote"] == state["relevant_evidence"][0]["content"][where["start"] : where["end"]]
    assert "默认超时" not in str(state["trace"])
    state.update(await make_repair_answer_node(llm)(state))
    assert state["citation_valid"] and [s["source_id"] for s in state["citations"]] == ["S2"]
    assert state["draft_answer"].startswith("这个设置很重要。")
    assert "撤回" in state["draft_answer"] and "60" not in state["draft_answer"]
    assert "缓存占用内存 1 MB【S2】" in state["draft_answer"]
    llm.bind.assert_not_called()


async def test_same_score_wrong_row_and_conflicting_evidence():
    out = await review_answer(
        {
            "draft_answer": "模型 A 得分 85【S1】",
            "relevant_evidence": [evidence("模型 A 得分 82\n模型 B 得分 85")],
        }
    )
    assert out.checks[0]["status"] == "conflict"
    assert out.checks[0]["references"][0]["quote"] == "模型 A 得分 82"
    out = await review_answer(
        {
            "draft_answer": "模型 A 得分 85【S1、S2】",
            "relevant_evidence": [evidence("模型 A 得分 82"), evidence("模型 A 得分 85", 2)],
        }
    )
    assert out.checks[0]["reason"] == "conflicting_evidence"
    assert len(out.checks[0]["references"]) == 2 and "存在分歧" in out.answer


async def test_table_edit_preserves_row_shape_and_citation_on_next_cell():
    out = await review_answer(
        {
            "draft_answer": "| 模型 A | 得分 85【S1】 | 默认超时 30 秒【S2】 |",
            "relevant_evidence": [evidence("模型 B 得分 85"), evidence("默认超时 30 秒", 2)],
        }
    )
    assert out.answer.count("|") == 4
    assert "85" not in out.answer and "30 秒【S2】" in out.answer


def reviewer(proof, status="supported"):
    mock = MagicMock()
    mock.bind.return_value.ainvoke = AsyncMock(
        return_value=AIMessage(
            content=json.dumps(
                {
                    "checks": [{"id": 0, "status": status, "proof": proof}],
                }
            )
        )
    )
    return mock


async def test_model_proof_must_be_exact_and_failure_is_never_support():
    state = {
        "draft_answer": "默认启用缓存【S1】",
        "relevant_evidence": [evidence("缓存会默认启用。")],
    }
    valid = reviewer([{"index": 0, "quote": "缓存会默认启用"}])
    result = await review_answer(state, valid)
    assert result.checks[0]["status"] == "supported"
    assert result.checks[0]["method"] == "model"
    hallucinated = reviewer([{"index": 0, "quote": "默认启用缓存"}])
    assert (await review_answer(state, hallucinated)).checks[0]["status"] != "supported"
    hallucinated.bind.return_value.ainvoke.side_effect = TimeoutError
    result = await review_answer(state, hallucinated)
    assert result.answer == state["draft_answer"]
    assert result.checks[0]["status"] == "insufficient"
    hallucinated.bind.return_value.ainvoke.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await review_answer(state, hallucinated)


async def test_an_unrelated_counterquote_cannot_withdraw_a_different_subject():
    state = {
        "draft_answer": "模型 A 支持缓存【S1】",
        "relevant_evidence": [
            evidence("模型 A 的配置和模型 B 的配置不同，模型 B 的缓存另有说明。")
        ],
    }
    model = reviewer([{"index": 0, "quote": "模型 B 的缓存另有说明"}], status="conflict")
    result = await review_answer(state, model)
    model.bind.return_value.ainvoke.assert_awaited_once()
    assert result.answer == state["draft_answer"]
    assert not result.checks[0]["withdrawn"] and result.checks[0]["status"] == "insufficient"


async def test_joint_review_gated_and_budgeted():
    state = {
        "draft_answer": "\n".join(["模型 A 支持缓存【S1、S2】。"] * 8),
        "relevant_evidence": [
            evidence("模型 A 的配置见附录。"),
            evidence("允许缓存且支持缓存。", 2),
        ],
    }
    model = reviewer(
        [{"index": 0, "quote": "模型 A 的配置见附录"}, {"index": 1, "quote": "允许缓存且支持缓存"}]
    )
    out = await review_answer(state, model)
    assert out.checks[0]["status"] == "supported"
    assert len(out.checks[0]["references"]) == 2
    model.bind.return_value.ainvoke.assert_awaited_once()
    assert len(json.loads(model.bind.return_value.ainvoke.await_args.args[0][1].content)) == 6
    assert out.checks[-1]["status"] != "supported"
    model.reset_mock()
    await review_answer({**state, "request_deadline": 0.1}, model)
    model.bind.assert_not_called()


@pytest.mark.parametrize(
    ("text", "bounded"),
    [
        ("该论文未报告 FLOPs【S1】。", "已读范围内未找到 FLOPs"),
        ("原文明确未提到这个细节。", "已读范围内未找到这个细节"),
        (
            "The paper does not report energy consumption.",
            "The excerpts checked do not show energy",
        ),
        (
            "The authors never list the exact seed.",
            "The excerpts checked do not show the exact seed",
        ),
    ],
)
async def test_search_miss_cannot_establish_full_source_absence(text, bounded):
    outcome = await review_answer(
        {
            "draft_answer": text,
            "relevant_evidence": [evidence("Table 1: development accuracy.")],
        }
    )
    assert bounded in outcome.answer
    assert outcome.checks[0]["reason"] == "read_scope"
    assert outcome.checks[0]["status"] == "insufficient"
    assert ("【S1】" in text) == ("【S1】" in outcome.answer)


@pytest.mark.parametrize(
    "text",
    [
        "如果论文未报告结果，应保留未知。",
        "论文未报告这些结果吗？",
        "已读范围内未找到结果。",
        "\x60\x60\x60text\n该论文未报告能耗\n\x60\x60\x60",
        "\x60The paper does not report X.\x60",
        "> 原文未报告这个细节。",
    ],
)
async def test_read_scope_preserves_conditionals_questions_and_code(text):
    assert (
        await review_answer(
            {
                "draft_answer": text,
                "relevant_evidence": [evidence("Unrelated.")],
            }
        )
    ).answer == text


async def test_missing_numeric_marker_is_unchecked_without_hijacking_cited_followup():
    raw = (
        "准确率为 95%。默认超时为 30 秒【S1】。"
        "\n# 第 3 组实验\n示例 \x60默认超时为 60 秒\x60。\n"
        "2. 延迟是 7 ms。【S2】"
    )
    out = await review_answer(
        {
            "draft_answer": raw,
            "relevant_evidence": [evidence("默认超时为 30 秒。"), evidence("延迟是 7 ms。", 2)],
        }
    )
    assert out.answer == raw
    unverified = [c for c in out.checks if c["reason"] == "uncited_quantity"]
    assert len(unverified) == 1 and "95%" in unverified[0]["claim"]
    assert unverified[0]["status"] == "unchecked" and not unverified[0]["references"]
    assert len([c for c in out.checks if c["status"] == "supported"]) == 2


@pytest.mark.parametrize(
    "line",
    [
        "- **默认读取超时**是 60 秒【S1】。",
        "- **默认读取超时是 60 秒【S1】**。",
        "- **默认读取超时是 60 秒**【S1】。",
        "- __默认读取超时是 60 秒【S1】__。",
    ],
)
async def test_withdrawing_a_bold_claim_preserves_the_list_and_other_claims(line):
    out = await review_answer(
        {
            "draft_answer": line + "\n- **默认读取超时**是 30 秒【S1】。",
            "relevant_evidence": [evidence("默认读取超时是 30 秒。")],
        }
    )
    first, second = out.answer.splitlines()
    assert first.startswith("- 〔") and first.endswith("〕。")
    assert second == "- **默认读取超时**是 30 秒【S1】。"


def test_a_negated_alternative_is_not_a_negated_result():
    from app.verification.facts import check_fragment, frame

    assert frame("TREC-CAR").datasets != frame("TREC").datasets
    for text in (
        "33.5 对应 TREC-CAR 的 Test MAP 列，并非 MS MARCO 分数",
        "The MAP score is 33.5, not the MRR score",
    ):
        finding = check_fragment(text, "TREC-CAR MAP score 33.5")
        assert finding.status == "insufficient" and not finding.locked
    assert check_fragment("默认不支持缓存", "默认支持缓存").status == "conflict"


def test_table_ordinals_are_not_scores_but_missing_score_markers_still_count():
    from app.agent.reading_limits import uncited_quantities

    text = (
        "| 顺序 | 名称 | 值 |\n|---|---|---|\n| 3 | MRR@10 | - |\n"
        "| 4 | MAP | 35.6 |\n\n| 成绩 | 指标 |\n|---|---|\n| 5 | MAP |"
    )
    notes = uncited_quantities(text, 8)
    assert len(notes) == 2
    assert "35.6" in notes[0]["claim"] and "5" in notes[1]["claim"]


async def test_strict_unknown_does_not_require_fabricating_a_source():
    llm = MagicMock()
    state = {
        "draft_answer": "论文没有报告能耗。",
        "knowledge_policy": "strict_sources",
        "relevant_evidence": [evidence("The accuracy was 91%.")],
    }
    state.update(await make_validate_citations_node(llm)(state))
    state.update(await make_repair_answer_node(llm)(state))
    assert state["citation_valid"] and state["citations"] == []
    assert state["draft_answer"] == "已读范围内未找到能耗。"
    for text in (
        "未找到原文，但延迟是 23 秒。",
        "无法确定。默认超时为 45 秒。",
        "I cannot confirm this, but the value is 30 s.",
    ):
        result = await make_validate_citations_node(llm)({**state, "draft_answer": text})
        assert not result["citation_valid"]
    llm.bind.assert_not_called()


@pytest.mark.parametrize(
    "suffix",
    [
        "，所以它是唯一可用的方法",
        "，说明了新算法的有效性",
        "，而且是首次达到",
        " and also beats every baseline",
    ],
)
def test_matching_number_does_not_certify_extraneous_interpretation(suffix):
    assert check_fragment("模型 A 准确率 85%" + suffix, "模型 A 准确率为 85%").status != "supported"


async def test_first_withdrawn_table_row_does_not_hide_proof_of_the_next_row(monkeypatch):
    from app.agent.table_proof import CellProof
    from app.verification.facts import Finding, frame

    proof = {"source_id": "S2", "quote": "30", "start": 0, "end": 2}
    monkeypatch.setattr(
        "app.agent.claim_review.table_proofs",
        AsyncMock(
            return_value={
                1: CellProof(Finding("supported", "table_cell", True), [proof], frame("得分 30")),
            }
        ),
    )
    out = await review_answer(
        {
            "draft_answer": "| 模型 A | 得分 85【S1】 |\n| BERT Large | 得分 30【S2】 |",
            "relevant_evidence": [evidence("模型 B 得分 85"), evidence("30", 2)],
        }
    )
    assert out.checks[0]["withdrawn"]
    assert out.checks[1]["references"] == [proof]
    assert "30【S2】" in out.answer


@pytest.mark.parametrize(
    "claim,expected,reason",
    [
        ("物理页码：PDF 第 3 页", "supported", "page_locator"),
        ("PDF page 3", "supported", "page_locator"),
        ("原文在第 5 页", "conflict", "different_page"),
        ("第 5 页的默认超时为 30 秒", "conflict", "different_page"),
        ("第 3 页的默认超时为 60 秒", "conflict", "value"),
        ("33.5", "unchecked", "scope_missing"),
    ],
)
async def test_page_scope_is_checked_independently_of_claim_content(claim, expected, reason):
    audit = await review_answer(
        {
            "draft_answer": claim + "【S1】",
            "relevant_evidence": [
                {
                    "source_type": "document",
                    "page": 3,
                    "content": "默认超时为 30 秒。\n33.5",
                }
            ],
        }
    )
    assert len(audit.checks) == 1
    check = audit.checks[0]
    assert (check["status"], check["reason"]) == (expected, reason)
    if expected == "conflict":
        assert check["withdrawn"] and claim not in audit.answer
    if reason == "page_locator":
        assert check["references"][0]["page"] == 3
