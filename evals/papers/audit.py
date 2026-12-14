"""Reopen the ten pinned PDFs and independently validate every retrieval receipt.

No model calls. Numeric trace files are safe to share with the public fixture.
Raw sandbox databases, logs and provider outputs stay in their original run.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

from langchain_core.documents import Document

from evals.guarded import run_directory
from evals.papers.corpus import DEFAULT_CACHE, GOLD, MANIFEST, Paper, cases, sha
from evals.papers.retrieval import CONTROLS, _change, benchmark_dir, receipt, summarize


def _why(stage: dict, possible: set[int], required: int) -> dict:
    """Identify the first loss of each anchor along the fixed rerank path."""
    missing = defaultdict(list)
    for i in range(required):
        present = {name for name, item in stage.items() if str(i) in item["groups"]}

        if "selected8" in present:
            reason = "kept"
        elif i not in possible:
            reason = "not_in_single_chunk"
        elif not ("dense_pool" in present or "fts5_pool" in present):
            reason = "not_retrieved"
        elif "pool" not in present:
            reason = "pool_drop"
        elif "reranked" not in present:
            reason = "outside_rerank_top8"
        else:
            reason = "context_drop"
        missing[reason].append(i)
        if "with_neighbors" in present and "selected8" not in present:
            missing["recovered_by_neighbor"].append(i)
    return dict(missing)


def _verify_controls(stage: dict, limits: dict) -> None:
    if set(stage) != set(limits):
        raise ValueError("Missing retrieval stage")
    for name, item in stage.items():
        if len(item["chunks"]) > limits[name]:
            raise ValueError(f"{name} quota exceeded")
    for a, b in (("fts5_pool", "fts5"), ("dense_pool", "dense"), ("pool", "rrf")):
        if stage[a]["chunks"][: limits[b]] != stage[b]["chunks"]:
            raise ValueError(f"{b} was not a prefix of {a}")
    if not all(item in stage["pool"]["chunks"] for item in stage["reranked"]["chunks"]):
        raise ValueError("Reranking changed the candidate set")
    if (
        stage["with_neighbors"]["chunks"][: len(stage["selected8"]["chunks"])]
        != stage["selected8"]["chunks"]
    ):
        raise ValueError("Reading a neighbor changed the retained evidence")


async def audit(run: Path, folder: Path, cache: Path) -> dict:
    def read(name):
        return json.loads((run / name).read_text(encoding="utf-8"))

    summary = read("paper-summary.json")
    resources = read("resource.json")
    raw = (run / "paper-rows.jsonl").read_bytes()
    records = [json.loads(line) for line in raw.splitlines()]
    questions = {case["id"]: case for case in cases()}
    if (
        summary["gold"] != sha(GOLD.read_bytes())
        or resources.get("exit_code") != 0
        or not summary["full"]
        or summary["missing"]
        or any(row.get("failure") for row in records)
        or len(records) != len(questions)
        or {row["id"] for row in records} != set(questions)
        or summarize(records) != summary["results"]
    ):
        raise ValueError("Expected a complete, internally consistent run of the pinned benchmark")
    attribution = {}
    aggregate = defaultdict(Counter)
    papers = {}
    rows = []
    for row in records:
        key = row["id"]
        case = questions[key]
        split = row["split"]
        name = case["paper"]
        if (
            name != row["paper"]
            or MANIFEST[name]["split"] != split
            or len(case["evidence"]) != row["required"]
        ):
            raise ValueError(f"Incorrect scope or denominator for {key}")
        if name not in papers:
            paper = Paper.load(cache, name)
            docs = {
                (c["page"], c["chunk_index"]): Document(
                    page_content=c["content"],
                    metadata={
                        "document_id": name,
                        "page": c["page"],
                        "chunk_index": c["chunk_index"],
                    },
                )
                for c in await paper.chunks()
            }
            if len(docs) != summary["chunks"][name]:
                raise ValueError(f"Chunking drift in {name}")
            papers[name] = paper, docs
        paper, docs = papers[name]
        paper.check(case)
        stages = row["stages"]
        _verify_controls(stages, summary["cutoffs"])
        for stage, details in stages.items():
            rebuilt = receipt(paper, case, [docs[tuple(locator)] for locator in details["chunks"]])
            if json.loads(json.dumps(rebuilt)) != details:
                raise ValueError(f"Physical page or range mismatch in {key} at {stage}")
        for a, b in CONTROLS:
            if row["changes"][b] != _change(stages[a]["first"], stages[b]["first"]):
                raise ValueError(f"Incorrect rank delta for {key}")
            left, right = (set(map(int, stages[k]["groups"])) for k in (a, b))
            if row["group_changes"][b] != {
                "gained": sorted(right - left),
                "lost": sorted(left - right),
            }:
                raise ValueError(f"Incorrect coverage delta for {key}")
        possible = set(receipt(paper, case, list(docs.values()))["groups"])
        why = _why(stages, possible, row["required"])
        attribution[key] = why
        aggregate[split].update({k: len(v) for k, v in why.items()})
        compact = {"id": key, "split": split, "required": row["required"]}
        for k in summary["cutoffs"]:
            compact[k + "_rank"] = stages[k]["first"]
            compact[k + "_covered"] = len(stages[k]["groups"]) if row["required"] else None
        compact["rank_change"] = row["changes"]["reranked"] if row["required"] else None
        compact.update({key + "_ms": value for key, value in row["ms"].items()})
        rows.append(compact)
    report = {
        "run": summary,
        "resource": resources,
        "source": read("source.json"),
        "attribution": aggregate,
        "questions": attribution,
        "by_paper": {
            name: summarize([r for r in records if r["paper"] == name])[MANIFEST[name]["split"]][
                "metrics"
            ]
            for name in MANIFEST
        },
    }
    (folder / "retrieval.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    with (folder / "retrieval.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    # Only emit validated public fields. Extra log messages and model text do not belong here.
    with (folder / "retrieval-traces.jsonl").open("w", encoding="utf-8") as handle:
        for row in records:
            selected = {
                k: row[k]
                for k in (
                    "id",
                    "split",
                    "paper",
                    "required",
                    "stages",
                    "ms",
                    "changes",
                    "group_changes",
                )
            }
            handle.write(json.dumps(selected, separators=(",", ":")) + "\n")
    return {
        "rows": len(records),
        "verified": len(records) * len(summary["cutoffs"]),
        "coverage": aggregate,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", help="Directory name of the completed full run")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    args = parser.parse_args()
    print(
        json.dumps(asyncio.run(audit(run_directory(args.directory), benchmark_dir(), args.cache)))
    )
