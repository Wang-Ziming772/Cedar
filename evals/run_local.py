"""Run deterministic Agent routing evaluations without external services."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

EXPECTED_FIELDS = {
    "intent",
    "retrieval_scope",
    "knowledge_policy",
    "needs_fresh_information",
    "requires_document_retrieval",
    "answer_detail",
    "task_type",
}


def load_cases(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for line_number, raw_line in enumerate(
        path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        if not raw_line.strip():
            continue
        try:
            case = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"line {line_number}: invalid JSON") from exc
        if not isinstance(case, dict):
            raise ValueError(f"line {line_number}: case must be an object")
        if not isinstance(case.get("id"), str) or not case["id"].strip():
            raise ValueError(f"line {line_number}: id is required")
        if not isinstance(case.get("question"), str) or not case["question"].strip():
            raise ValueError(f"line {line_number}: question is required")
        expected = case.get("expected")
        if not isinstance(expected, dict) or not expected:
            raise ValueError(f"line {line_number}: expected is required")
        unknown_fields = set(expected) - EXPECTED_FIELDS
        if unknown_fields:
            names = ", ".join(sorted(unknown_fields))
            raise ValueError(f"line {line_number}: unsupported expected fields: {names}")
        retrieval_mode = case.get("retrieval_mode", "fallback")
        if retrieval_mode not in {"documents", "fallback", "hybrid"}:
            raise ValueError(f"line {line_number}: invalid retrieval_mode")
        cases.append(case)
    if not cases:
        raise ValueError("evaluation set is empty")
    return cases


async def evaluate_case(case: dict[str, Any]) -> dict[str, Any]:
    """Evaluate one case through the real deterministic prepare_question node."""
    from app.agent.nodes import make_prepare_question_node

    # The standalone-question cases below never call this placeholder. Supplying
    # no Ollama router guarantees the no-network local branch is exercised.
    prepare_question = make_prepare_question_node(cast(Any, object()))
    actual = await prepare_question(
        {
            "original_question": case["question"],
            "retrieval_mode": case.get("retrieval_mode", "fallback"),
            "available_document_names": case.get("document_names", []),
            "messages": [],
        }
    )
    expected = case["expected"]
    mismatches = [
        {
            "field": field,
            "expected": expected_value,
            "actual": actual.get(field),
        }
        for field, expected_value in expected.items()
        if actual.get(field) != expected_value
    ]
    trace = actual.get("trace") or [{}]
    return {
        "id": case["id"],
        "passed": not mismatches and not actual.get("failure_reason"),
        "expected": expected,
        "actual": {field: actual.get(field) for field in EXPECTED_FIELDS},
        "strategy": trace[-1].get("strategy"),
        "mode_strategy": actual.get("mode_strategy"),
        "mode_profile": actual.get("mode_profile"),
        "mismatches": mismatches,
        "failure_reason": actual.get("failure_reason"),
    }


async def run_evals(cases_path: Path, result_path: Path) -> dict[str, Any]:
    cases = load_cases(cases_path)
    results = [await evaluate_case(case) for case in cases]
    passed = sum(1 for result in results if result["passed"])
    summary = {
        "generated_at": datetime.now(UTC).isoformat(),
        "total": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "results": results,
    }
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Cedar offline Agent routing evals")
    parser.add_argument(
        "--cases",
        type=Path,
        default=Path(__file__).with_name("cases.jsonl"),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).with_name("results") / "latest.json",
    )
    args = parser.parse_args()
    summary = asyncio.run(run_evals(args.cases, args.output))
    print(
        f"Agent evals: {summary['passed']}/{summary['total']} passed; "
        f"{summary['failed']} failed."
    )
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
