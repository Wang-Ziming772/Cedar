"""Export numeric receipts from pinned public fixtures, without databases or text excerpts."""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path

from app.verification.artifacts import _safe_cell
from evals.guarded import run_directory
from evals.papers.answers import generated_context, selection, summarize
from evals.papers.corpus import EXTENSION, GOLD, LIBRARY, sha, source
from evals.papers.retrieval import benchmark_dir


def read(path: Path, name: str) -> dict:
    return json.loads((path / name).read_text(encoding="utf-8"))


def save(path: Path, name: str, data: dict) -> None:
    with (path / name).open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")


def run_info(path: Path) -> dict:
    resources = read(path, "resource.json")
    if resources.get("exit_code") != 0:
        raise ValueError("Expected a completed run")
    return {"resource": resources, "source": read(path, "source.json")}


def answers(path: Path, split: str, only: str | None = None) -> dict:
    summary = read(path, "answers-summary.json")
    rows = [json.loads(s) for s in (path / "answers.jsonl").read_bytes().splitlines()]
    known = {q["id"]: q for q in selection(split, only)}
    expected = list(known)
    if split == "dev":
        expected.insert(1, "monobert-1-follow")
    fixture = EXTENSION if split == "extension" else GOLD
    if (
        [row["id"] for row in rows] != expected
        or sha(fixture.read_bytes()) != summary["gold"]
        or summary["failed"]
        or summary["missing"]
        or not summary["indexed"]
        or not summary["all_local_sources"]
    ):
        raise ValueError("Unexpected question set, data drift, or incomplete answers")
    records = []
    for row in rows:
        case = known[row["id"].removesuffix("-follow")]
        if (
            row["required"] != len(case["evidence"])
            or sha(row["reply"].encode()) != row["answer_sha256"]
        ):
            raise ValueError("Invalid evidence count or answer fingerprint")
        path_info = row["path"]
        files = path_info["files"]
        context = generated_context(row)
        if bool(files["included"]) != bool(context["pages"]):
            raise ValueError("Context attribution does not match the graph")
        if bool(files["cited"]) != bool(row["quotes"]):
            raise ValueError("Source count does not match the saved answer")
        records.append(
            {
                "id": row["id"],
                "kind": (
                    "follow"
                    if row["follow_up"]
                    else case.get("type", "answerable" if row["required"] else "unknown")
                ),
                "seconds": row["seconds"],
                "answer_sha256": row["answer_sha256"],
                "files": files,
                "partial": path_info.get("partial", False),
                "retrieval_rounds": row["nodes"].count("retrieve_documents"),
                "required": row["required"],
                "located": {
                    name: item["anchors"]
                    for name, item in (
                        ("retrieved", row["retrieved"]),
                        ("context", context),
                        ("cited", row["cited"]),
                    )
                },
                "citations": [
                    {k: quote[k] for k in ("key", "page", "quote_sha256", "on_page", "exact_span")}
                    for quote in row["quotes"]
                ],
                "checks": Counter(c["status"] for c in row["checks"]),
                "withdrawn": sum(bool(c["withdrawn"]) for c in row["checks"]),
            }
        )
    return {
        **run_info(path),
        "config": {
            k: summary[k]
            for k in (
                "mode",
                "model",
                "effort",
                "timeout",
                "context",
                "answer",
                "indexed",
                "dense",
                "reranker",
                "gold",
                "peak_reserved_mib",
                "peak_allocated_mib",
            )
        },
        "summary": summarize(rows),
        "results": records,
    }


def version_receipts(path: Path) -> dict:
    result = read(path, "technical.json")
    cases = []
    for info in result["cases"]:
        name = info["id"]
        if name not in {"sqlite-py-default", "pandas-cow", "go-loop"}:
            raise ValueError("Expected the pinned technical tasks")
        doc = read(path, name + ".json")
        items = []
        for row in doc["rows"]:
            items.append(
                {
                    "status": row["status"],
                    "type": row["kind"],
                    "quotes": [
                        {"role": ref["role"], "sha256": sha(ref["excerpt"].encode())}
                        for ref in row.get("evidence", [])
                    ],
                }
            )
        cases.append({**info, "results": items})
    return {**run_info(path), "model": result["model"], "corpus": result["corpus"], "cases": cases}


def comparison(path: Path, output: Path) -> None:
    doc = read(path, "comparison.json")
    summary = read(path, "demo-summary.json")
    cells = []
    ids = {}
    for n, row in enumerate(doc["rows"], 1):
        paper = row["source_version_id"]
        if paper not in {"monobert", "monot5", "colbert"}:
            raise ValueError("Unexpected demonstration paper")
        data = row["cells"]
        block = data["value"]
        ref = next(e for e in row["evidence"] if e["id"] in block["ref_ids"])
        location = ref["location"]
        page = int(location["page"])
        ids[row["id"]] = n
        cells.append(
            {
                "row": n,
                "paper": paper,
                "page": page,
                "table": location["table_id"],
                **{k: data[k]["value"] for k in ("model", "dataset", "split", "metric", "k")},
                "score": block["value"] or None,
                "status": block["status"],
                "reason": block["reason"],
                "pdf": source(paper) + f"#page={page}",
                "bbox": ref.get("bbox") or location.get("bbox"),
            }
        )
    with (output / "measurements.csv").open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, list(cells[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows({key: _safe_cell(value) for key, value in c.items()} for c in cells)
    comparisons = []
    for pair in doc["comparisons"]:
        comparisons.append(
            {
                "left": ids[pair["left"]],
                "right": ids[pair["right"]],
                "status": pair["status"],
                "scope": pair["scope"],
                "different": pair["different"],
                "missing": pair["missing"],
                "right_minus_left": (pair.get("calculation") or {}).get("value"),
            }
        )
    if sum(c["score"] is not None for c in cells) != summary["exact_cells"]:
        raise ValueError("Mismatch between located and reference cells")
    if len(comparisons) != summary["pairs"]:
        raise ValueError("Missing pairwise checks")
    save(
        output,
        "comparison.json",
        {
            **run_info(path),
            "summary": summary,
            "values": cells,
            "pairs": comparisons,
        },
    )


def web_receipt(path: Path, case: str) -> dict:
    from evals.papers.public import QUESTIONS

    item = read(path, "public.json")
    spec = LIBRARY["lost"]
    if (
        item["case"] != case
        or item["question"] != QUESTIONS[case]
        or item["local_retrievals"]
        or item["search_calls"] > 1
        or item["pages_attempted"] > 2
        or not item["quotes"]
        or item.get("loaded_embedding")
        or item.get("loaded_reranker")
    ):
        raise ValueError("Unexpected public data or scope")
    for quote in item["quotes"]:
        if (
            quote["url"] not in {source("lost"), source("lost").removesuffix("v3")}
            or quote["sha256"] != spec["sha256"]
            or not quote["exact"]
            or not quote["same_pdf"]
        ):
            raise ValueError("Unexpected search citation")
    return {
        **run_info(path),
        "answer_sha256": sha(item["reply"].encode()),
        **{
            k: item[k]
            for k in (
                "case",
                "model",
                "effort",
                "question",
                "seconds",
                "quotes",
                "nodes",
                "search_calls",
                "search_results",
                "pages_attempted",
                "evidence_pages",
                "local_retrievals",
                "loaded_torch",
            )
        },
        **{k: item.get(k) for k in ("embedding_provider", "reranker_provider")},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    labels = {"frozen": "holdout", "replay": "holdout", "extension": "extension", "follow": "dev"}
    for key in (*labels, "technical", "demo", "search", "link", "layout", "quotes"):
        parser.add_argument("--" + key)
    args = parser.parse_args()
    output = benchmark_dir()
    for key, split in labels.items():
        if run := getattr(args, key):
            save(output, key + ".json", answers(run_directory(run), split))
    for stage in ("layout", "quotes"):
        if run := getattr(args, stage):
            save(
                output,
                stage + ".json",
                answers(run_directory(run), "extension", "splade-1,splade-3,splade-4"),
            )
    for case in ("search", "link"):
        if run := getattr(args, case):
            save(output, case + ".json", web_receipt(run_directory(run), case))
    if args.technical:
        save(output, "versions.json", version_receipts(run_directory(args.technical)))
    if args.demo:
        comparison(run_directory(args.demo), output)


if __name__ == "__main__":
    main()
