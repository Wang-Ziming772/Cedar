"""Offline statement perturbations over the three independently transcribed tables."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections import Counter
from decimal import Decimal
from pathlib import Path

from app.agent.claim_review import review_answer
from app.db.models.source import EvidenceSpan
from app.db.session import async_session, engine
from app.verification.papers.cells import text_of
from evals.papers.corpus import DEFAULT_CACHE, sha
from evals.papers.demo import (
    KB,
    PAPERS,
    PARTITION,
    TASK,
    USER,
    run_task,
    seed,
    validate_measurements,
)
from evals.papers.retrieval import benchmark_dir


def controls(row: dict, rows: list[dict]):
    """Choose a different score from the same column without peeking at verdicts."""
    model = text_of(row, "model")
    score = text_of(row, "value")
    series = [
        other
        for other in rows
        if other["source_version_id"] == row["source_version_id"]
        and text_of(other, "split") == text_of(row, "split")
    ]
    if score:
        other_score = next(
            alt for other in series if (alt := text_of(other, "value")) and alt != score
        )
        yield "as_printed", model, score, 10, "supported", "table_cell"
        yield "row_swap", model, other_score, 10, "conflict", "value"
        yield "offset", model, str(Decimal(score) + Decimal("1.3")), 10, "conflict", "value"
        yield "unit", model, score + "%", 10, "insufficient", "unit"
        yield "cutoff", model, score, 20, "insufficient", "different_metrics"
    else:
        yield "blank_zero", model, "0", 10, "insufficient", "source_blank"

    def short(label: str) -> str:
        return re.sub(r"\s*[\[(].*", "", label).strip()

    if sum(short(text_of(r, "model")) == short(model) for r in series) > 1:
        yield "ambiguous", short(model), score or "0", 10, "insufficient", "ambiguous_row"


async def exercise(rows: list[dict]) -> list[dict]:
    cases = []
    async with async_session() as db:
        for number, row in enumerate(rows, 1):
            ref_id = row["cells"]["value"]["ref_ids"][0]
            data = next(e for e in row["evidence"] if e["id"] == ref_id)
            span = await db.get(EvidenceSpan, data["span_id"])
            paper = row["source_version_id"]
            assert span and span.source_version_id == paper
            item = {
                "source_type": "document",
                "document_id": paper,
                "source_version_id": paper,
                "parse_build_id": span.parse_build_id,
                "span_id": span.id,
                "content": span.text,
                "page": data["location"]["page"],
                "title": paper,
            }
            split = text_of(row, "split")
            for kind, model, value, k, status, reason in controls(row, rows):
                answer = f"{model} 的 {split} MRR@{k} 为 {value}【S1】。"
                state = {
                    "partition_id": PARTITION,
                    "user_id": USER,
                    "selected_document_ids": [paper],
                    "knowledge_base_ids": [KB],
                    "draft_answer": answer,
                    "relevant_evidence": [item],
                }
                review = await review_answer(state, sessions=async_session)
                (check,) = review.checks
                assert (check["status"], check["reason"]) == (status, reason), (
                    number,
                    kind,
                    check["status"],
                    check["reason"],
                )
                assert check["method"] == "rule"
                if kind != "ambiguous":
                    assert len(check["frame"]["values"]) == 1
                    assert "train" not in check["frame"]["splits"]
                assert check["withdrawn"] == (status != "supported") == (review.answer != answer)
                # A matching score in another row is not an acceptable citation.
                if reason in {"table_cell", "value", "unit", "source_blank"}:
                    refs = [ref for ref in check["references"] if ref["field"] == "value"]
                    (ref,) = refs
                    assert all(ref[key] == data[key] for key in ("span_id", "start", "end"))
                    assert ref["quote"] == data["excerpt"]
                cases.append(
                    {
                        "row": number,
                        "case": kind,
                        "model": model,
                        "score": value,
                        "k": k,
                        "paper": paper,
                        "split": split,
                        "verdict": check["status"],
                        "reason": check["reason"],
                        "withdrawn": check["withdrawn"],
                    }
                )
    return cases


async def main() -> None:
    folder = benchmark_dir()
    if (
        not __debug__
        or os.environ.get("CUDA_VISIBLE_DEVICES") != "-1"
        or os.environ.get("DEEPSEEK_API_KEY") != "offline"
    ):
        raise RuntimeError("Use the offline CPU guard with assertions enabled.")
    try:
        await seed(DEFAULT_CACHE)
        study = await run_task(
            {
                "client_request_id": "paper-claim-controls",
                "paper_source_version_ids": list(PAPERS),
                "goal": TASK,
                "metrics": ["MRR@10"],
            }
        )
        validate_measurements(study)
        cases = await exercise(study["rows"])
    finally:
        await engine.dispose()
    counts = Counter(c["case"] for c in cases)
    result = {
        "type": "synthetic_controls",
        "gold": sha(Path(__file__).with_name("demo-cells.json").read_bytes()),
        "source": json.loads((folder / "source.json").read_bytes()),
        "counts": dict(counts),
        "verified": len(cases),
        "withdrawn": sum(c["withdrawn"] for c in cases),
        "cases": cases,
    }
    with (folder / "claim-controls.json").open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(counts)


if __name__ == "__main__":
    asyncio.run(main())
