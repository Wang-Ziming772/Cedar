"""Exercise missing facts, repeated hits and the strict local answer boundary."""

from types import SimpleNamespace

import pytest

from app.agent import nodes
from app.agent.document_reading import merge_rounds, partial_support
from app.agent.evidence_path import evidence_path
from app.agent.routing import route_after_grade
from app.agent.schemas import EvidenceGrade
from app.core.config import settings

EXTRACT = "The optimizer used a fixed learning rate of 0.01."
GAP = "Memory use of the optimizer"


def hit(n, query="original", doc="a", **extra):
    return {
        "source_type": "document",
        "document_id": doc,
        "chunk_id": f"p{n}",
        "evidence_id": f"{doc}-p{n}",
        "content": EXTRACT if not n else f"Background chapter {n}.",
        "query_matches": [query],
        **extra,
    }


def test_partial_quote_can_span_a_pdf_line_break_without_rewriting_source():
    wrapped = EXTRACT.replace("a fixed", "a\r\n  fixed")
    item = hit(0, content=wrapped)
    assert partial_support([item], [EXTRACT], ["a"])
    assert item["content"] == wrapped
    assert not partial_support([item], [EXTRACT], ["b"])
    assert not partial_support([hit(0, content=wrapped + " " + EXTRACT)], [EXTRACT], ["a"])


@pytest.mark.parametrize(
    ("source", "quote"),
    [
        ("124 examples were used for training.", "24 examples were used"),
        ("−32 degrees in the test.", "32 degrees in the test"),
        ("The threshold is 0.25", "The threshold is 0.2"),
        ("After 7 000 steps", "After 7000 steps"),
        ("The accuracy is 85%", "The accuracy is 85"),
        ("The parameter was set to 4.2", "The parameter was set to 4"),
    ],
)
def test_partial_quote_cannot_turn_one_number_into_another(source, quote):
    assert not partial_support([hit(0, content=source)], [quote], ["a"])


def test_rewrite_preserves_rank_provenance_and_bounded_previous_support():
    current = [hit(i, "rewrite", rerank_rank=i) for i in range(1, 9)]
    previous = [hit(9), hit(0), hit(1), hit(10, is_prior_snapshot=True)]
    merged = merge_rounds(
        previous, current, [hit(11, is_prior_snapshot=True)], retained=[hit(0)], limit=8
    )
    assert [item["chunk_id"] for item in merged] == [f"p{i}" for i in (*range(1, 9), 0, 11)]
    assert merged[0]["rerank_rank"] == 1
    assert merged[0]["query_matches"] == ["original", "rewrite"]
    assert current[0]["query_matches"] == ["rewrite"]


def state(**updates):
    return {
        "knowledge_policy": "strict_sources",
        "retrieval_mode": "documents",
        "document_evidence": [hit(0), hit(1)],
        "standalone_question": "What learning rate and memory consumption are reported?",
        "source_lock": "named_document",
        "target_document_ids": ["a"],
        "answer_sections": ["Method", "Settings"],
        "document_queries": ["original", "alternative spelling"],
        "document_retrieval_round": settings.max_retrieval_rounds,
        "rewrite_count": settings.max_rewrites,
        **updates,
    }


async def grade(monkeypatch, data, **changes):
    base = {
        "relevant_evidence_ids": ["0"],
        "sufficient": False,
        "missing_information": [GAP],
        "partial_quotes": [EXTRACT],
        "freshness_covered": True,
    }

    async def structured(*args, **kwargs):
        return EvidenceGrade(**{**base, **changes}), {}

    monkeypatch.setattr(nodes, "structured_output_with_retry", structured)
    return await nodes.make_grade_document_evidence_node(None)(data)


@pytest.mark.parametrize("strategy", [True, False])
async def test_partial_answer_requires_literal_support_in_scope_and_exhausted_retries(
    monkeypatch, strategy
):
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", strategy)
    data = state()
    result = await grade(monkeypatch, data)
    assert result["document_partial"] and not result["evidence_sufficient"]
    assert (
        route_after_grade({**data, **result, "document_retrieval_round": 1, "rewrite_count": 0})
        == "rewrite_document_queries"
    )
    assert route_after_grade(data | result) == "generate_answer"
    assert route_after_grade(data | result | {"failure_reason": "error"}) == "insufficient_response"
    assert (
        route_after_grade(data | result | {"relevant_evidence": [hit(0, doc="b")]})
        == "insufficient_response"
    )
    path = evidence_path({**data, **result, "trace": [{"node": "generate_answer"}]})
    assert path["partial"] is True and GAP not in str(path) and EXTRACT not in str(path)
    assert GAP not in str(result["trace"])


@pytest.mark.parametrize(
    "changes",
    [
        {"partial_quotes": ["Fabricated quote about the experiment"]},
        {"partial_quotes": ["0.01"]},
        {"partial_quotes": []},
        {"missing_information": []},
        {"relevant_evidence_ids": ["1"]},
        {"relevant_evidence_ids": ["7"], "missing_information": [], "sufficient": True},
    ],
)
async def test_unrelated_or_missing_quotes_cannot_unlock_documents(monkeypatch, changes):
    data = state()
    result = await grade(monkeypatch, data, **changes)
    assert not result["document_partial"] and not result["evidence_sufficient"]
    assert route_after_grade(data | result) == "insufficient_response"


async def test_query_paraphrases_are_not_new_user_requirements(monkeypatch):
    data = state()
    result = await grade(monkeypatch, data, sufficient=True, missing_information=[])
    assert result["trace"][0]["unmatched_queries"] == 1
    assert result["evidence_sufficient"] and not result["document_partial"]
    assert route_after_grade(data | result) == "generate_answer"


async def test_rewrite_uses_bounded_gap_hints_only_inside_the_request(monkeypatch):
    async def structured(_llm, _type, messages, **kwargs):
        assert GAP not in messages[0].content and GAP in messages[1].content
        assert "x" * 181 not in messages[1].content
        return SimpleNamespace(queries=["optimizer memory"]), {}

    monkeypatch.setattr(nodes, "structured_output_with_retry", structured)
    result = await nodes.make_rewrite_document_queries_node(None)(
        state(rewrite_count=0, document_gaps=[GAP, "x" * 999])
    )
    assert GAP not in str(result)
    assert result["document_queries"] == ["optimizer memory"]


def test_abstention_does_not_count_as_delivering_evidence_to_the_generator():
    from evals.papers.answers import summarize

    item = {
        "id": "synthetic",
        "required": 1,
        "quotes": [],
        "checks": [],
        "no_web": True,
        "final_evidence": {"anchors": {"0": ["S2"]}},
    }
    for name, expected in (("insufficient_response", 0), ("generate_answer", 1)):
        report = summarize([{**item, "nodes": [name]}])
        assert report["located"]["final_evidence"] == expected
