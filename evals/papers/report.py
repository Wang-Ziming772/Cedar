"""Build the standalone public acceptance explorer from committed numeric receipts.

This module includes neither the application nor a browser, model or service.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
TEMPLATE = HERE / "report_template.html"
ANSWER_RUNS = ("extension", "frozen", "replay", "layout", "quotes", "follow")
STAGES = ("fts5", "dense", "rrf", "reranked", "legacy_cap4", "selected8", "with_neighbors")
FOLLOW_UP = "请追溯刚才的 Eval 分数。它在原论文第几页、哪个表、哪一行？"


def read(name: str) -> Any:
    return json.loads((RESULTS / f"{name}.json").read_bytes())


def lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def retrieval(prefix: str) -> dict:
    data = read(prefix + "retrieval")
    scores = data["run"]["results"]["holdout"]
    rows = []
    for item in lines(RESULTS / (prefix + "retrieval-traces.jsonl")):
        if item["split"] != "holdout" or not item["required"]:
            continue
        rows.append(
            {
                "id": item["id"],
                "required": item["required"],
                "ranks": {
                    stage: [item["stages"][stage]["first"], item["stages"][stage]["groups"]]
                    for stage in STAGES
                },
                "delta": item["changes"]["reranked"],
                "ms": item["ms"]["rerank"],
                "loss": data["questions"][item["id"]],
            }
        )
    return {
        "scores": {k: scores["metrics"][k] for k in STAGES},
        "changes": scores["changes"],
        "latency": scores["latency_ms"]["rerank"],
        "attribution": data["attribution"]["holdout"],
        "source": data["source"]["backend"]["sha256"][:10],
        "rows": rows,
    }


def payload() -> dict:
    extra = json.loads((HERE / "extension.json").read_bytes())
    library = {**json.loads((HERE / "manifest.json").read_bytes()), **extra["papers"]}
    sources = {}
    for name, spec in library.items():
        if not re.fullmatch(r"[0-9]{4}\.[0-9]{4,5}v[1-9]\d*", spec["arxiv"]):
            raise ValueError("Unexpected source")
        sources[name] = {
            "url": "https://arxiv.org/pdf/" + spec["arxiv"],
            "title": spec["title"],
        }
    questions = {}
    for case in lines(HERE / "cases.jsonl") + extra["cases"]:
        questions[case["id"]] = {
            "question": case["question"],
            "expected": case["expected"],
            "paper": case["paper"],
            "pages": [a[0] for a in case["evidence"]],
        }
    questions["monobert-1-follow"] = {
        **questions["monobert-1"],
        "question": FOLLOW_UP,
        "expected": "第 3 页表 1，BERT Large 行，Eval 为 35.8。",
    }

    review = read("review")
    answers = {}
    for name in ANSWER_RUNS:
        doc = read(name)
        records = []
        for row in doc["results"]:
            note = review[name][row["id"]]
            if note["sha256"] != row["answer_sha256"]:
                raise ValueError("Review and answer do not match")
            records.append(
                {
                    "id": row["id"],
                    "kind": row["kind"],
                    "status": note["verdict"],
                    "note": note["note"],
                    "flow": [len(row["located"][s]) for s in ("retrieved", "context", "cited")],
                    "required": row["required"],
                    "refs": [[q["key"], q["page"]] for q in row["citations"]],
                    "seconds": row["seconds"],
                    "checks": row["checks"],
                }
            )
        answers[name] = {
            "items": records,
            "summary": doc["summary"],
            "source": doc["source"]["backend"]["sha256"][:10],
        }
    versions = []
    for row in read("versions")["cases"]:
        versions.append(
            {
                **{
                    k: row[k]
                    for k in (
                        "id",
                        "quality",
                        "supported_rows",
                        "rows",
                        "exact_quotes",
                        "quote_checks",
                        "gold_anchors",
                        "gold_size",
                        "seconds",
                    )
                },
                "note": review["versions"][row["id"]],
            }
        )
    web = {}
    for name in ("search", "link"):
        item = read(name)
        if item["answer_sha256"] != review[name]["sha256"]:
            raise ValueError("Web review and answer do not match")
        web[name] = {
            **{
                k: item[k]
                for k in (
                    "question",
                    "search_calls",
                    "search_results",
                    "pages_attempted",
                    "local_retrievals",
                    "seconds",
                )
            },
            "note": review[name]["note"],
            "pdf": sources["lost"]["url"] + "#page=" + str(item["quotes"][0]["page"]),
        }
    comparison = read("comparison")
    controls = read("claim-controls")
    by_number = {r["row"]: r for r in comparison["values"]}
    for case in controls["cases"]:
        record = by_number[case["row"]]
        if any(record[k] != case[k] for k in ("paper", "split")) or (
            case["case"] != "ambiguous" and case["model"] != record["model"]
        ):
            raise ValueError("Statement and table record disagree")
    for measurement in comparison["values"]:
        expected = sources[measurement["paper"]]["url"] + "#page=" + str(measurement["page"])
        if measurement["pdf"] != expected:
            raise ValueError("Unexpected paper link")
    return {
        "sources": sources,
        "questions": questions,
        "comparison": {
            "summary": comparison["summary"],
            "values": comparison["values"],
            "controls": controls["cases"],
            "pairs": [
                [
                    p["left"],
                    p["right"],
                    p["status"],
                    p["different"],
                    p["missing"],
                    p["right_minus_left"],
                ]
                for p in comparison["pairs"]
            ],
        },
        "bench": [retrieval(""), retrieval("layout-")],
        "answers": answers,
        "review": review["method"],
        "versions": versions,
        "web": web,
    }


def render() -> str:
    template = TEMPLATE.read_text(encoding="utf-8")
    raw = json.dumps(payload(), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    encoded = raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    if template.count("{{DATA}}") != 1:
        raise ValueError("Missing or duplicate data slot")
    return template.replace("{{DATA}}", encoded)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    options = parser.parse_args()
    path = RESULTS / "index.html"
    data = render().encode()
    if options.check:
        if data != path.read_bytes():
            raise ValueError("Regenerate the explorer after changing the public receipts")
    else:
        path.write_bytes(data)
    print(path.name, len(data), hashlib.sha256(data).hexdigest())


if __name__ == "__main__":
    main()
