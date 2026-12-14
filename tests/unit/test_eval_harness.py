"""Offline Agent routing evaluation harness tests."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from app.core.config import settings
from evals.run_local import evaluate_case, load_cases, run_evals


def test_stage_a_evaluation_set_covers_every_existing_mode_policy() -> None:
    root = Path(__file__).resolve().parents[2]
    cases = load_cases(root / "evals" / "cases.jsonl")
    mode_counts = Counter(case.get("retrieval_mode", "fallback") for case in cases)
    policy_counts = Counter(
        case["expected"].get("knowledge_policy") for case in cases
    )
    fresh_counts = Counter(
        case["expected"].get("needs_fresh_information") for case in cases
    )

    assert len(cases) >= 36
    assert mode_counts["fallback"] >= 30
    assert mode_counts["documents"] >= 3
    assert mode_counts["hybrid"] >= 3
    assert policy_counts["strict_sources"] >= 19
    assert policy_counts["model_primary"] >= 17
    assert fresh_counts[True] >= 6
    assert fresh_counts[False] >= 30


def test_load_cases_validates_required_schema(tmp_path) -> None:
    path = tmp_path / "cases.jsonl"
    path.write_text(
        json.dumps({"id": "missing-question", "expected": {}}) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="question"):
        load_cases(path)


@pytest.mark.asyncio
async def test_evaluate_case_uses_real_local_prepare_question_path() -> None:
    result = await evaluate_case(
        {
            "id": "source-summary",
            "question": "请总结上传文档的所有要点",
            "retrieval_mode": "fallback",
            "document_names": [],
            "expected": {
                "intent": "summary",
                "retrieval_scope": "document_wide",
                "knowledge_policy": "strict_sources",
                "needs_fresh_information": False,
            },
        }
    )

    assert result["passed"] is True
    assert result["actual"]["intent"] == "summary"
    assert result["strategy"] == "local"
    assert result["mode_strategy"] == "v2"
    assert result["mode_profile"] == "fallback"


@pytest.mark.asyncio
async def test_stage_d_profiles_preserve_classification_and_only_raise_depth(
    monkeypatch,
) -> None:
    """Stage D keeps routing semantics while making mode-specific depth visible."""
    root = Path(__file__).resolve().parents[2]
    cases = load_cases(root / "evals" / "cases.jsonl")
    snapshots: dict[bool, dict[str, dict]] = {}

    for enabled in (False, True):
        monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", enabled)
        results = [await evaluate_case(case) for case in cases]
        assert all(result["passed"] for result in results)
        assert {result["mode_strategy"] for result in results} == {
            "v2" if enabled else "legacy"
        }
        snapshots[enabled] = {
            result["id"]: result["actual"]
            for result in results
        }

    for case_id, legacy in snapshots[False].items():
        profiled = snapshots[True][case_id]
        stable_fields = {
            "intent",
            "retrieval_scope",
            "knowledge_policy",
            "needs_fresh_information",
            "requires_document_retrieval",
        }
        assert {
            key: profiled[key] for key in stable_fields
        } == {
            key: legacy[key] for key in stable_fields
        }
        detail_rank = {"standard": 0, "detailed": 1, "exhaustive": 2}
        assert detail_rank[profiled["answer_detail"]] >= detail_rank[legacy["answer_detail"]]
        if profiled["task_type"] != legacy["task_type"]:
            assert profiled["task_type"] == "pedagogical_explanation"


@pytest.mark.asyncio
async def test_run_evals_persists_counts_and_failures(tmp_path) -> None:
    cases_path = tmp_path / "cases.jsonl"
    result_path = tmp_path / "results" / "latest.json"
    cases = [
        {
            "id": "pass",
            "question": "你好",
            "expected": {"intent": "chitchat"},
        },
        {
            "id": "fail",
            "question": "你好",
            "expected": {"intent": "comparison"},
        },
    ]
    cases_path.write_text(
        "\n".join(json.dumps(case, ensure_ascii=False) for case in cases) + "\n",
        encoding="utf-8",
    )

    summary = await run_evals(cases_path, result_path)
    persisted = json.loads(result_path.read_text(encoding="utf-8"))

    assert summary["total"] == 2
    assert summary["passed"] == 1
    assert summary["failed"] == 1
    assert persisted == summary
