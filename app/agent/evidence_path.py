"""Connect authorized local retrieval receipts to the context and final references."""

from __future__ import annotations

from typing import Any

from app.agent.state import EvidenceDict, RAGState
from app.retrieval.diagnostics import short_key


def grade_keys(items: list[EvidenceDict]) -> list[str]:
    return [
        short_key(e.get("chunk_id") or e.get("span_id"))
        for e in items
        if e.get("source_type") == "document" and (e.get("chunk_id") or e.get("span_id"))
    ]


def source_counts(
    state: RAGState,
    items: list[EvidenceDict],
    references: set[str],
) -> dict[str, int]:
    targets = set(state.get("target_document_ids") or [])
    if not targets:
        return {}
    found = {e.get("document_id") for e in state.get("document_evidence", [])}
    included = set()
    cited = set()
    for index, item in enumerate(items, 1):
        key = item.get("document_id")
        if key in targets and item.get("source_type") == "document":
            included.add(key)
            if f"S{index}" in references:
                cited.add(key)
    return {
        "requested": len(targets),
        "retrieved": len(targets.intersection(found | included)),
        "included": len(included),
        "cited": len(cited),
    }


def scope_instruction(state: RAGState, items: list[EvidenceDict]) -> str:
    """Insert only numeric coverage, never file names, in the system message."""
    counts = source_counts(state, items, set())
    if not counts or counts["included"] == counts["requested"]:
        return ""
    return (
        f"\nOnly {counts['included']} of {counts['requested']} selected files have excerpts in "
        "the current context. Say this explicitly. Do not claim that all selected sources "
        "were verified or infer absence in a file from a missing excerpt."
    )


def evidence_path(state: RAGState) -> dict[str, Any] | None:
    """Only opaque chunk keys cross this boundary. No question, excerpts or titles."""
    reports = state.get("retrieval_reports", [])
    exact = [
        {"id": short_key(item["span_id"]), "selected_rank": rank}
        for rank, item in enumerate(state.get("document_evidence", []), 1)
        if item.get("span_id") and not item.get("chunk_id")
    ]
    if state.get("retry_from_run_id"):
        keys = grade_keys(state.get("document_evidence", []))
        reports = [
            {
                "status": "restored",
                "rows": [{"id": key, "selected_rank": i} for i, key in enumerate(keys, 1)],
                "selected": len(keys),
                "candidates": len(keys),
            }
        ]
    elif exact:
        reports = [
            *reports,
            {
                "status": "structure",
                "rows": exact[:128],
                "selected": len(exact),
                "candidates": len(exact),
                "truncated": len(exact) > 128,
            },
        ]
    adjacent = state.get("adjacent_keys", [])
    if adjacent and not state.get("retry_from_run_id"):
        reports = [
            *reports,
            {
                "status": "adjacent",
                "rows": [{"id": key, "selected_rank": i} for i, key in enumerate(adjacent, 1)],
                "selected": len(adjacent),
                "candidates": len(adjacent),
            },
        ]
    graded = state.get("graded_keys", [])
    steps = state.get("trace", [])
    generated = any(step.get("node") == "generate_answer" for step in steps)
    items = state.get("relevant_evidence", []) if generated else []
    context: dict[str, str] = {}
    references = {ref["source_id"] for ref in state.get("citations", []) if ref.get("source_id")}
    for index, item in enumerate(items, 1):
        if item.get("source_type") == "document" and (
            key := item.get("chunk_id") or item.get("span_id")
        ):
            context[short_key(key)] = f"S{index}"
    counts = source_counts(state, items, references)
    if not reports and not context and not counts:
        return None
    grade_rank = {key: n for n, key in enumerate(graded, 1)}
    receipts = []
    for report in reports[:8]:
        rows = []
        for original in report["rows"]:
            row = dict(original)
            key = row["id"]
            if key in grade_rank:
                row["grade_rank"] = grade_rank[key]
            if key in context:
                row["context"] = context[key]
                row["cited"] = context[key] in references
            elif "selected_rank" in row:
                if key not in grade_rank:
                    row["dropped"] = "grade" if "graded_keys" in state else "not_graded"
                else:
                    row["dropped"] = "context_budget" if generated else "not_generated"
            rows.append(row)
        receipts.append({**report, "rows": rows})
    return {
        **{
            key: step[key]
            for step in steps
            if step.get("node") == "generate_answer"
            for key in ("first_delta_ms", "first_answer_ms")
            if key in step
        },
        **({"files": counts} if counts else {}),
        **({"partial": True} if generated and state.get("document_partial") else {}),
        "rounds": receipts,
        "grade_fallback": any(
            step.get("node") in {"grade_document_evidence", "grade_and_merge_evidence"}
            and step.get("result") in {"fallback", "failure"}
            for step in steps
        ),
        "generation_ms": sum(
            int(step.get("duration_ms", 0))
            for step in steps
            if step.get("node") == "generate_answer"
        ),
        "context": list(context.values()),
        "cited": sorted(references),
    }
