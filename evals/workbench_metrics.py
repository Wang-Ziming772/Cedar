"""Summarize measured latency and evidence-anchor proxies without scoring semantics."""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
from collections import Counter
from pathlib import Path

from evals.workbench import load_cases


def _budget(entries: list[dict]) -> dict:
    totals: Counter = Counter()
    samples = 0
    for entry in entries:
        if used := entry.get("budget"):
            totals.update(used)
            samples += 1
    if "active_seconds" in totals:
        totals["active_seconds"] = round(totals["active_seconds"], 3)
    return {
        "samples_with_usage": samples,
        "observed": dict(totals),
    }


def _timing(values: list[float]) -> dict:
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "p50_seconds": round(statistics.median(ordered), 3) if ordered else None,
        "p95_seconds_nearest_rank": ordered[math.ceil(len(ordered) * 0.95) - 1]
        if ordered
        else None,
    }


def observed_legacy_responses(log: Path) -> dict:
    """Count received HTTP responses, a lower bound on legacy model attempts."""
    calls = []
    current = None
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        if re.search(r'"POST /api/v1/partitions/[^/]+/conversations HTTP/[^"]+" 201', line):
            current = Counter()
        elif current is not None:
            if match := re.search(
                r'POST https://api\.deepseek\.com/chat/completions "HTTP/[\d.]+ (\d{3})',
                line,
            ):
                current[match.group(1)] += 1
            elif re.search(
                r'"POST /api/v1/partitions/[^/]+/conversations/[^/]+/messages HTTP/[^"]+" \d{3}',
                line,
            ):
                calls.append(current)
                current = None
    responses: Counter = Counter()
    for call in calls:
        responses.update(call)
    return {"closed_legacy_requests": len(calls), "observed_response_statuses": dict(responses)}


def summary(catalog: dict, results: list[dict]) -> dict:
    blind_ids = {
        case["id"]
        for case in catalog["cases"]
        if catalog["families"][case["family"]]["split"] == "blind"
    }
    representative = {case["id"] for case in catalog["cases"] if case.get("representative")}
    arms = {}
    for arm in ("legacy", "workbench"):
        entries = [r for r in results if r["arm"] == arm and r["case"] in representative]
        times = [r["seconds"] for r in entries if r["status"] == "completed"]
        first_progress = [
            r["first_item_observed_seconds"]
            for r in entries
            if r.get("first_item_observed_seconds") is not None
        ]
        arms[arm] = {
            "statuses": Counter(r["status"] for r in entries),
            **_timing(times),
            "first_progress_observation": _timing(first_progress),
            "budget": _budget(entries),
        }
    blind = [
        r
        for r in results
        if r["arm"] == "workbench" and r["repeat"] == 1 and r["case"] in blind_ids
    ]
    return {
        "representative_repeat_timing": arms,
        "all_completed_request_timing": {
            arm: _timing(
                [r["seconds"] for r in results if r["arm"] == arm and r["status"] == "completed"]
            )
            for arm in ("legacy", "workbench")
        },
        "blind": {
            "target": len(blind_ids),
            "statuses": Counter(r["status"] for r in blind),
            "quality": Counter(r["quality"] for r in blind if r.get("quality")),
            "valid_citations": sum(r.get("valid_citations", 0) for r in blind),
            "checked_citations": sum(r.get("checked_citations", 0) for r in blind),
            "gold_anchors_in_valid_excerpts": sum(
                len(r.get("gold_anchors_in_valid_excerpts", [])) for r in blind
            ),
            "gold_assertions_in_runs": sum(r.get("gold_assertions", 0) for r in blind),
            "supported_rows": sum(r.get("supported_rows", 0) for r in blind),
            "budget": _budget(blind),
        },
        "workbench_total_budget": _budget([r for r in results if r["arm"] == "workbench"]),
        "human_scored": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--api-log", type=Path, help="Count visible model HTTP response statuses.")
    args = parser.parse_args()
    results = json.loads(args.results.read_text(encoding="utf-8"))
    catalog = load_cases()
    metrics = summary(catalog, results)
    if args.api_log:
        metrics["legacy_http_response_lower_bound"] = observed_legacy_responses(args.api_log)
    rendered = json.dumps(metrics, ensure_ascii=False, indent=2) + "\n"
    print(rendered, end="")


if __name__ == "__main__":
    main()
