"""Check published public receipts without running an encoder, browser, or LLM."""

import csv
import json
import re
import unicodedata
from collections import Counter
from decimal import Decimal
from itertools import combinations

import pytest

from evals.papers.corpus import EXTENSION, GOLD, cases, sha, source
from evals.papers.report import ANSWER_RUNS, HERE, RESULTS, lines, read, render
from evals.papers.retrieval import summarize


@pytest.mark.parametrize("prefix", ["", "layout-"])
def test_aggregate_and_per_case_metrics_agree(prefix):
    doc = read(prefix + "retrieval")
    rows = lines(RESULTS / (prefix + "retrieval-traces.jsonl"))
    ids = {case["id"]: case for case in cases()}
    run = doc["run"]
    assert len(rows) == len(ids) == 50 and set(ids) == {row["id"] for row in rows}
    assert run["gold"] == sha(GOLD.read_bytes()) and run["full"] and not run["missing"]
    assert run["results"] == summarize(rows)
    with (RESULTS / (prefix + "retrieval.csv")).open(encoding="utf-8-sig", newline="") as stream:
        csv_rows = list(csv.DictReader(stream))
    for row, csv_row in zip(rows, csv_rows, strict=True):
        assert row["id"] == csv_row["id"]
        assert row["required"] == len(ids[row["id"]]["evidence"])
        stages = row["stages"]
        for label, result in stages.items():
            ranks = result["groups"]
            assert all(0 <= int(key) < row["required"] for key in ranks)
            assert all(0 < rank <= len(result["chunks"]) for rank in ranks.values())
            assert result["first"] == min(ranks.values(), default=None)
            assert len(result["chunks"]) <= run["cutoffs"][label]
            assert csv_row[label + "_rank"] == str(result["first"] or "")
            assert csv_row[label + "_covered"] == (str(len(ranks)) if row["required"] else "")
        assert stages["legacy_cap4"]["chunks"] == stages["selected8"]["chunks"][:4]
        assert stages["rrf"]["chunks"] == stages["pool"]["chunks"][:8]
        assert all(c in stages["pool"]["chunks"] for c in stages["reranked"]["chunks"])
        assert all(c in stages["with_neighbors"]["chunks"] for c in stages["selected8"]["chunks"])
    metrics = run["results"]["holdout"]["metrics"]["reranked"]
    assert metrics["positive"] == 24 and metrics["anchors"] == 64
    assert metrics["hit_count"] == 22
    assert metrics["covered"] == (57 if prefix else 55)


def test_every_comparison_and_numeric_operand_has_a_source():
    doc = read("comparison")
    transcription = json.loads((HERE / "demo-cells.json").read_bytes())

    def label(raw):
        return re.sub(r"\s*\(", " (", unicodedata.normalize("NFKC", raw)).strip()

    gold = {}
    for paper, table in transcription.items():
        for name, *values in table["rows"]:
            for split, value in zip(table["splits"], values, strict=True):
                gold[paper, label(name), split] = value
    assert len(gold) == len(doc["values"]) == 37
    by_id = {}
    for row in doc["values"]:
        key = row["paper"], label(row["model"]), row["split"]
        assert gold.pop(key) == row["score"]
        assert row["pdf"] == source(row["paper"]) + "#page=" + str(row["page"])
        assert row["page"] == transcription[row["paper"]]["page"]
        assert row["table"] == transcription[row["paper"]]["table"]
        x, y, r, b = row["bbox"]
        assert x < r and y < b
        if row["score"] is None:
            assert row["reason"] == "source_blank"
        else:
            assert row["status"] == "supported"
            by_id[row["row"]] = row
    assert len(by_id) == 30
    possible = set(combinations(by_id, 2))
    for pair in doc["pairs"]:
        ids = (pair["left"], pair["right"])
        possible.remove(ids)
        a, b = (by_id[n] for n in ids)
        if pair["status"] == "comparable":
            assert pair["scope"] == "column"
            for key in ("paper", "table", "metric", "k", "split", "dataset"):
                assert a[key] == b[key]
            assert Decimal(pair["right_minus_left"]) == Decimal(b["score"]) - Decimal(a["score"])
        else:
            assert pair["right_minus_left"] is None
    assert not possible and len(doc["pairs"]) == 435
    assert Counter(p["status"] for p in doc["pairs"]) == Counter(doc["summary"]["counts"])
    assert doc["summary"]["invalid_calculations"] == 0
    with (RESULTS / "measurements.csv").open(encoding="utf-8-sig", newline="") as stream:
        cells = list(csv.DictReader(stream))
    for cell, row in zip(cells, doc["values"], strict=True):
        assert cell["score"] == (row["score"] or "") and cell["pdf"] == row["pdf"]
        assert not any(s.lstrip().startswith(("=", "+", "-", "@")) for s in cell.values())


def test_synthetic_controls_match_their_original_rows_and_expected_verdicts():
    rows = {row["row"]: row for row in read("comparison")["values"]}
    suite = read("claim-controls")
    cases = suite["cases"]
    assert suite["gold"] == sha((HERE / "demo-cells.json").read_bytes())
    assert len(cases) == suite["verified"] == 165
    assert sum(c["withdrawn"] for c in cases) == suite["withdrawn"] == 135
    assert Counter(c["case"] for c in cases) == suite["counts"]
    assert len({(c["case"], c["row"]) for c in cases}) == len(cases)
    for case in cases:
        row = rows[case["row"]]
        kind, score = case["case"], case["score"]
        assert case["withdrawn"] == (kind != "as_printed")
        assert case["k"] == (20 if kind == "cutoff" else 10)
        assert row["paper"] == case["paper"] and row["split"] == case["split"]
        assert case["model"] == row["model"] or kind == "ambiguous"
        if kind in {"as_printed", "cutoff"}:
            assert score == row["score"]
        elif kind == "row_swap":
            assert score != row["score"]
            assert any(
                r["paper"] == row["paper"] and r["split"] == row["split"] and r["score"] == score
                for r in rows.values()
            )
        elif kind == "unit":
            assert score == row["score"] + "%"
        elif kind == "offset":
            assert Decimal(score) == Decimal(row["score"]) + Decimal("1.3")
        elif kind == "blank_zero":
            assert row["score"] is None and score == "0"
        elif kind == "ambiguous":
            assert case["model"] != row["model"] and row["model"].startswith(case["model"])
        assert (case["verdict"], case["reason"]) == {
            "as_printed": ("supported", "table_cell"),
            "cutoff": ("insufficient", "different_metrics"),
            "unit": ("insufficient", "unit"),
            "row_swap": ("conflict", "value"),
            "offset": ("conflict", "value"),
            "blank_zero": ("insufficient", "source_blank"),
            "ambiguous": ("insufficient", "ambiguous_row"),
        }[kind]


@pytest.mark.parametrize("group", ANSWER_RUNS)
def test_qa_provenance_is_bound_to_each_answer(group):
    doc = read(group)
    review = read("review")[group]
    fixture = EXTENSION if group in {"layout", "quotes", "extension"} else GOLD
    assert doc["config"]["gold"] == sha(fixture.read_bytes())
    rows = doc["results"]
    summary = doc["summary"]
    assert not summary["failed"] and summary["runs"] == len(rows)
    assert summary["all_local_sources"]
    assert set(review) == {r["id"] for r in rows}
    for row in rows:
        assert review[row["id"]]["sha256"] == row["answer_sha256"]
        assert all(c["exact_span"] and c["on_page"] for c in row["citations"])
        assert all(k < row["required"] for k in map(int, row["located"]["cited"]))
    primary = [row for row in rows if row["kind"] != "follow"]
    for key, stage in (
        ("retrieved", "retrieved"),
        ("final_evidence", "context"),
        ("cited", "cited"),
    ):
        assert summary["located"][key] == sum(len(r["located"][stage]) for r in primary)
    assert sum(r["required"] for r in primary) == summary["required"]
    assert sum(len(r["citations"]) for r in rows) == summary["citations"]
    assert sum((Counter(r["checks"]) for r in rows), Counter()) == summary["checks_by_application"]


def test_live_public_receipts_and_version_boundaries():
    for name, count in [("search", 1), ("link", 0)]:
        row = read(name)
        assert not row["local_retrievals"] and row["search_calls"] == count
        assert row["quotes"] and all(
            q["same_pdf"] and q["exact"] and q["page"] == 6 for q in row["quotes"]
        )
    tasks = read("versions")["cases"]
    assert len(tasks) == 3 and all(t["quality"] == "partial" for t in tasks)
    for task in tasks:
        assert len(task["results"]) == task["rows"]
        assert sum(r["status"] == "supported" for r in task["results"]) == task["supported_rows"]
        assert sum(len(r["quotes"]) for r in task["results"]) == task["exact_quotes"]


def test_standalone_report_is_current_and_contains_no_private_payloads():
    assert render().encode() == (RESULTS / "index.html").read_bytes()
    for path in RESULTS.iterdir():
        assert path.suffix in (".html", ".csv", ".json", ".jsonl")
        body = path.read_text(encoding="utf-8-sig")
        assert not re.search(
            r"(?i)(?:tvly-|sk-[a-z0-9_-]{15,}|_api_key|password|auth_token|cookie|"
            r"localhost|127\.0\.0\.1|[a-z]:\\|['\"](?:excerpt|claim|reply|reasoning_content)['\"]\s*:)",
            body,
        ), path
