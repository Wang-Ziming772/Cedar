"""Research workbench through the native SQLite queue, no remote service."""

from __future__ import annotations

import asyncio
import copy
import csv
import io
from datetime import timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.core.errors import InvalidRequestError
from app.db.base import utcnow
from app.db.models.document import Document
from app.db.models.source import EvidenceSpan, SourceVersion
from app.db.models.verification import ArtifactRevision, VerificationRun, VerificationStep
from app.verification.artifacts import (
    edit_revision,
    export_report,
    get_private_revision,
    prepare_evidence,
    revision_snapshot,
)
from app.verification.comparison import Passage
from app.verification.contracts import (
    ExecutionStopped,
    IdempotencyConflict,
    PaperComparisonCreate,
    RevisionEdit,
    RunCreate,
    VerificationNotFound,
)
from app.verification.engine import execute_verification
from app.verification.papers import execution
from app.verification.papers.comparability import compare
from app.verification.papers.extraction import apply_result
from app.verification.papers.tables import table_rows
from app.verification.runtime import VerificationWorker
from app.verification.source_deletion import redact_verification_history
from app.verification.sources import digest
from app.verification.store import cancel_run, get_private_run
from tests.unit.test_verification_runtime import (
    AUTHOR,
    COLLEAGUE,
    PARTITION,
    submit,
)
from tests.unit.test_verification_runtime import (
    verification_db as verification_db,
)

CONFIG = {
    "Model": "Alpha",
    "Dataset": "MIRACL",
    "Language": "Chinese",
    "Split": "Dev",
    "Protocol": "Re-ranking",
    "Candidates": "100",
    "Baseline": "BM25",
    "Metric": "MRR",
    "K": "10",
    "Value": "35.8",
    "Unit": "%",
    "Direction": "↑",
}


def paper(**values):
    data = {**CONFIG, **values}
    return "\n".join(
        "| " + " | ".join(cols) + " |"
        for cols in [list(data), ["---"] * len(data), list(data.values())]
    )


def parse(text, vid="old"):
    passage = Passage(f"{vid}-span", "paper", vid, text, "", 0, {"page": 1})
    rows, _ = table_rows([passage], "compare retrieval", ["MRR@10"])
    return rows[0]


def create(**updates):
    return PaperComparisonCreate.model_validate(
        {
            "task_type": "paper_comparison",
            "client_request_id": "paper-1",
            "goal": "Compare MRR@10",
            "metrics": ["MRR@10"],
            "paper_source_version_ids": ["old", "new", "replacement"],
            **updates,
        }
    )


async def seed(factory):
    async with factory() as db:
        for i, (key, text) in enumerate(
            [
                ("old", paper()),
                ("new", paper(Model="Bravo", Value="38.9")),
                ("replacement", paper(Model="Echo", Dataset="TREC", Value="46.2")),
            ]
        ):
            span = await db.get(EvidenceSpan, f"{key}-span")
            span.locator = {"page": i + 1}
            span.text, span.sha256 = text, digest(text)
        await db.commit()


async def published(factory, run_id):
    async with factory() as db:
        run = await get_private_run(db, PARTITION, AUTHOR, run_id)
        assert run.status == "completed", run.error_code
        obj, rev = await get_private_revision(
            db, PARTITION, AUTHOR, run.artifact_id, run.artifact_revision
        )
        return revision_snapshot(obj, rev)


def test_simple_markdown_cells_have_offsets_and_comparisons_are_signed():
    a, b = parse(paper()), parse(paper(Model="Bravo", Value="38.9"), "new")
    assert not a["gaps"]
    assert len(a["evidence"]) == 12
    for ev in a["evidence"]:
        assert ev["excerpt"] == paper()[ev["start"] : ev["end"]]
    assert compare(a, b)["calculation"]["value"] == "3.1"
    assert compare(b, a)["calculation"]["value"] == "-3.1"
    assert compare(a, b)["calculation"]["unit"] == "个百分点"
    assert compare(a, a)["status"] == "agreement"
    assert compare(a, parse(paper(Value="35.9"), "third"))["status"] == "conflict"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("Dataset", "BEIR"),
        ("Language", "English"),
        ("Split", "Eval"),
        ("Baseline", "TF-IDF"),
        ("Protocol", "full retrieval"),
        ("Candidates", "1000"),
        ("Unit", "ratio"),
        ("Direction", "↓"),
    ],
)
def test_never_rank_mismatched_settings(field, value):
    a = parse(paper())
    b = parse(paper(Model="Beta", Value="45", **{field: value}), "new")
    diff = compare(a, b)
    assert diff["status"] == "incomparable" and "calculation" not in diff


def test_missing_fields_unknown_wrong_k_and_duplicate_sources():
    missing = parse(paper(Model="Other", Language="—"), "new")
    assert missing["cells"]["language"]["status"] == "insufficient"
    diff = compare(parse(paper()), missing)
    assert diff["missing"] == ["language"] and "calculation" not in diff
    rows, total = table_rows([Passage("id", "paper", "p", paper(), "", 0, {})], "", ["MRR@100"])
    assert not rows and not total
    for bad in (["a"], ["a", "a"], ["a", "b", "c", "d", "e", "f"]):
        with pytest.raises(ValidationError):
            create(paper_source_version_ids=bad)


def test_model_observations_require_exact_qualified_sentences():
    quote = "Alpha on MIRACL achieved MRR@10 of 35.8%."
    output = {
        "id": "s",
        "model": "Alpha",
        "value": "35.8",
        "metric": "MRR@10",
        "dataset": "MIRACL",
        "quote": quote,
    }
    rows = []
    for text, overrides in (
        (quote, {"value": "35.9"}),
        (quote, {"model": "Beta"}),
        (quote, {"metric": "MRR@100"}),
        ("The paper did not show that " + quote, {}),
        (
            "Alpha on MIRACL achieved MRR@10 of 35.8% and Beta 44%.",
            {"quote": "Alpha on MIRACL achieved MRR@10 of 35.8%"},
        ),
    ):
        reply = {"observations": [{**output, **overrides}]}
        assert (
            apply_result(rows, reply, [Passage("s", "paper", "v", text, "", 0, {})], ["MRR@10"])
            == 0
        )
    assert not rows
    source = Passage("s", "paper", "v", quote, "", 0, {})
    assert apply_result(rows, {"observations": [output]}, [source], ["MRR@10"]) == 1
    assert rows[0]["cells"]["value"]["value"] == "35.8"


async def test_three_sources_immutable_edits_local_recheck_and_safe_exports(
    verification_db, monkeypatch
):
    await seed(verification_db)
    first, duplicate = await asyncio.gather(*(submit(verification_db, create()) for _ in range(2)))
    assert first == duplicate
    with pytest.raises(IdempotencyConflict):
        await submit(verification_db, create(metrics=["NDCG"]))
    with pytest.raises(VerificationNotFound):
        await submit(
            verification_db,
            create(client_request_id="bad", paper_source_version_ids=["old", "unknown"]),
        )
    worker = VerificationWorker(verification_db, execute_verification)
    assert await worker.run_once()
    original = await published(verification_db, first)
    assert original["kind"] == "paper_comparison" and original["quality"] == "verified"
    assert original["comparison_counts"]["comparable"] == 1
    assert original["comparison_counts"]["incomparable"] == 2
    assert original["comparisons"][0]["calculation"]["value"] == "3.1"
    artifact = original["artifact_id"]
    a, b, c = original["rows"]
    assert c["evidence"][0]["location"]["page"] == 3
    assert all(e["parse_build_id"] == "old-build" for e in a["evidence"])
    async with verification_db() as db:
        with pytest.raises(VerificationNotFound):
            await get_private_run(db, PARTITION, COLLEAGUE, first)
        run = await get_private_run(db, PARTITION, AUTHOR, first)
        broken = copy.deepcopy(original)
        wrong = broken["rows"][0]
        value_id = wrong["cells"]["value"]["ref_ids"][0]
        next(ref for ref in wrong["evidence"] if ref["id"] == value_id)["excerpt"] = "99"
        republished, _, partial = await prepare_evidence(db, run, broken)
        assert partial and not republished["rows"][0]["cells"]["value"]["value"]
        assert "calculation" not in republished["comparisons"][0]
    edit = RevisionEdit.model_validate(
        {
            "base_revision": 1,
            "rows": [
                {"id": a["id"], "cells": {"value": "999"}, "notes": "my note"},
                {"id": b["id"], "notes": "=1+1"},
            ],
        }
    )
    async with verification_db() as db:
        obj, rev = await edit_revision(db, PARTITION, AUTHOR, artifact, edit)
        edited = revision_snapshot(obj, rev)
        await db.commit()
    assert edited["revision"] == 2 and edited["quality"] == "partial"
    assert edited["rows"][0]["cells"]["value"]["origin"] == "manual"
    assert not edited["rows"][0]["cells"]["value"]["ref_ids"]
    assert not edited["comparison_counts"]["comparable"]
    assert edited["rows"][1]["evidence"] == b["evidence"] and edited["rows"][2] == c
    csv_text = export_report(edited, "csv")
    body = list(csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff"))))
    assert body[1]["notes"] == "'=1+1" and "old-span" in body[0]["evidence"]
    assert "manual" in body[0]["cell_provenance"] and "999" in body[0]["value"]
    assert "35.8" not in body[0]["evidence"]
    assert "原文" in export_report(original, "md") and "3.1" in export_report(original, "md")

    parent = {"artifact_id": artifact, "revision": 2}
    with pytest.raises(InvalidRequestError):
        await submit(verification_db, RunCreate(client_request_id="mixed", parent_revision=parent))
    # Simulate a different active parse after revision 1.
    async with verification_db() as db:
        source = await db.get(SourceVersion, "old")
        source.active_build_id = "future-build"
        await db.commit()
    second = await submit(
        verification_db,
        PaperComparisonCreate.model_validate(
            {
                "task_type": "paper_comparison",
                "client_request_id": "redo",
                "parent_revision": parent,
                "row_ids": [a["id"]],
            }
        ),
    )
    calls = []
    read_original = execution._read_version

    async def tracked(*args, **kwargs):
        calls.append((args[2], args[3]))
        return await read_original(*args, **kwargs)

    monkeypatch.setattr(execution, "_read_version", tracked)
    assert await worker.run_once()
    rechecked = await published(verification_db, second)
    assert calls == [("old", "old-build")]
    assert rechecked["revision"] == 3
    assert rechecked["rows"][0]["cells"]["value"]["value"] == "35.8"
    assert rechecked["rows"][0]["notes"] == "my note"
    assert rechecked["rows"][1:] == edited["rows"][1:]
    assert rechecked["comparisons"][0]["calculation"]["value"] == "3.1"
    assert rechecked["changes"]["modified"] == [a["id"]]
    assert (await published(verification_db, first))["rows"] == original["rows"]


async def test_recovery_resumes_only_unfinished_papers(verification_db, monkeypatch):
    await seed(verification_db)
    run_id = await submit(verification_db, create())
    worker = VerificationWorker(verification_db, execute_verification)
    ctx = await worker.claim()
    tried = []
    read_original = execution._paper

    async def interrupt(context, version, selected):
        tried.append(version)
        if len(tried) == 2:
            raise asyncio.CancelledError
        return await read_original(context, version, selected)

    monkeypatch.setattr(execution, "_paper", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await execute_verification(ctx)
    async with verification_db() as db:
        run = await db.get(VerificationRun, run_id)
        run.lease_expires_at = utcnow() - timedelta(seconds=1)
        await db.commit()
    assert await worker.run_once()
    assert tried == ["old", "new", "new", "replacement"]
    assert len((await published(verification_db, run_id))["rows"]) == 3
    with pytest.raises(ExecutionStopped):
        await ctx.progress("old_worker")


async def test_partial_and_cancelled_papers_do_not_revive_after_withdrawal(verification_db):
    await seed(verification_db)
    async with verification_db() as db:
        span = await db.get(EvidenceSpan, "replacement-span")
        span.text = "There is no such metric on this page."
        span.sha256 = digest(span.text)
        await db.commit()
    first = await submit(verification_db, create())
    worker = VerificationWorker(verification_db, execute_verification)
    assert await worker.run_once()
    report = await published(verification_db, first)
    assert report["quality"] == "partial"
    assert report["rows"][2]["basis"] == "missing"
    assert report["comparisons"][0]["status"] == "comparable"
    assert report["coverage"]["replacement"]["supplement_passes"] == 1
    cancelled = await submit(verification_db, create(client_request_id="cancel"))
    async with verification_db() as db:
        await cancel_run(db, PARTITION, AUTHOR, cancelled)
        await db.commit()
    assert not await worker.run_once()
    queued = await submit(verification_db, create(client_request_id="pending"))
    async with verification_db() as db:
        await redact_verification_history(db, PARTITION, document_id="replacement")
        doc = await db.get(Document, "replacement")
        doc.status = "deleting"
        await db.commit()
    async with verification_db() as db:
        assert (await db.get(VerificationRun, queued)).status == "cancelled"
        assert (await db.get(VerificationRun, cancelled)).stop_reason == "user_cancelled"
        assert not (await db.get(ArtifactRevision, (report["artifact_id"], 1))).report["rows"]
        for step in await db.scalars(
            select(VerificationStep).where(VerificationStep.run_id == first)
        ):
            assert step.result is None
        with pytest.raises(VerificationNotFound):
            await get_private_revision(db, PARTITION, AUTHOR, report["artifact_id"], 1)
    assert not await worker.run_once()


@pytest.mark.parametrize("failure", ["malformed", "integrity", "provider"])
async def test_failed_source_isolated_without_exposing_error_or_repeating_request(
    verification_db,
    monkeypatch,
    failure,
):
    await seed(verification_db)
    called = []
    if failure == "malformed":
        parse_table = execution.table_rows

        def broken(items, *args, **kwargs):
            if items[0].version == "replacement":
                raise ValueError("sensitive raw table")
            return parse_table(items, *args, **kwargs)

        monkeypatch.setattr(execution, "table_rows", broken)
    if failure == "integrity":
        async with verification_db() as db:
            span = await db.get(EvidenceSpan, "replacement-span")
            span.text = span.text.replace("46.2", "91.7")
            await db.commit()
    if failure == "provider":
        from app.verification.contracts import ExternalCallUnknown

        async def fail(*args, **kwargs):
            called.append(args[1])
            raise ExternalCallUnknown()

        monkeypatch.setattr(execution, "complete_once", fail)
        async with verification_db() as db:
            span = await db.get(EvidenceSpan, "replacement-span")
            span.text = paper(Model="Echo", Value="46.2", Language="—")
            span.sha256 = digest(span.text)
            await db.commit()
    ident = await submit(verification_db, create(allow_cloud=failure == "provider"))
    worker = VerificationWorker(verification_db, execute_verification)
    assert await worker.run_once()
    report = await published(verification_db, ident)
    assert report["quality"] == "partial" and "sensitive raw table" not in str(report)
    assert report["comparisons"][0]["calculation"]["value"] == "3.1"
    assert not await worker.run_once()
    last = report["rows"][-1]
    info = report["coverage"]["replacement"]
    if failure == "provider":
        assert len(called) == 1 and info["review_error"] == "ExternalCallUnknown"
        assert last["cells"]["value"]["value"] == "46.2"
    else:
        assert last["basis"] == "missing" and not last["evidence"]
        assert info["stop_reason"] == ("read_failed" if failure == "malformed" else "unreadable")
    assert all("calculation" not in p for p in report["comparisons"][1:])


async def test_source_failure_during_recheck_preserves_previous_rows(verification_db, monkeypatch):
    await seed(verification_db)
    worker = VerificationWorker(verification_db, execute_verification)
    initial = await submit(verification_db, create())
    assert await worker.run_once()
    report = await published(verification_db, initial)

    async def fail(*args):
        raise OSError("private location")

    monkeypatch.setattr(execution, "_paper", fail)
    attempt = PaperComparisonCreate(
        task_type="paper_comparison",
        client_request_id="read-again",
        parent_revision={"artifact_id": report["artifact_id"], "revision": 1},
        row_ids=[report["rows"][0]["id"]],
    )
    again = await submit(verification_db, attempt)
    assert await worker.run_once()
    revised = await published(verification_db, again)
    assert revised["quality"] == "partial" and "private location" not in str(revised)
    assert revised["rows"][0].pop("recheck") == "not_found"
    assert revised["rows"] == report["rows"]


def test_grouped_row_limit_keeps_complete_experimental_settings():
    lines = [
        "| Model | MRR@10 Dev | MRR@10 Eval |",
        "| --- | --- | --- |",
        *(f"| Method-{i} | {10 + i} | {20 + i} |" for i in range(12)),
    ]
    passage = Passage("span", "paper", "p", "\n".join(lines), "", 0, {})
    for limit in (5, 16):
        rows, count = table_rows([passage], "Method-11", ["MRR@10"], limit=limit)
        assert count == 24 and len(rows) == limit // 2 * 2
        assert rows[-1]["cells"]["model"]["value"] == "Method-11"
        for i in range(0, len(rows), 2):
            cells, next_cells = rows[i]["cells"], rows[i + 1]["cells"]
            assert cells["model"]["ref_ids"] == next_cells["model"]["ref_ids"]
            assert (cells["split"]["value"], next_cells["split"]["value"]) == ("Dev", "Eval")


def test_supplement_never_copies_another_named_models_candidate_count():
    from app.verification.papers.extraction import fill_literal

    row = parse(paper(Model="BERT Large", Candidates="", Baseline=""))
    sentence = "ColBERT uses the top 250 passages from BM25 on the MIRACL Dev set."
    fill_literal([row], [Passage("other", "paper", "old", sentence, "", 0, {})])
    assert not row["cells"]["candidates"]["value"]
    assert not row["cells"]["baseline"]["value"]
    text = "The MIRACL development set contains the top 1,000 pas-\nsages retrieved with BM25."
    fill_literal([row], [Passage("set", "paper", "old", text, "", 0, {})])
    assert row["cells"]["candidates"]["value"] == "1,000"
    assert row["cells"]["baseline"]["value"] == "BM25"
    assert any(e["excerpt"] == text for e in row["evidence"])


def test_citation_suffix_is_not_a_model_variant_and_edits_disable_disputes():
    from app.verification.contracts import RowEdit
    from app.verification.papers.publication import apply_edit

    base = parse(paper(Model="KNRM (Xiong et al., 2017)", Language=""))
    target = parse(paper(Model="KNRM", Value="10.1"), "new")
    variant = parse(paper(Model="KNRM (our training)", Value="10.1"), "new")
    assert compare(base, target)["status"] == "discrepancy"
    assert compare(base, variant)["status"] == "insufficient"
    apply_edit(target, RowEdit(id=target["id"], cells={"conditions": "other"}))
    pair = compare(base, target)
    assert pair["status"] == "insufficient" and "conditions" in pair["missing"]
    assert "calculation" not in pair


@pytest.mark.parametrize("marker", ["-", "—", "N/A", "未报告"])
def test_explicit_table_marker_carries_a_locator_but_no_implicit_score(marker):
    from app.verification.papers.cells import validate_row
    from app.verification.papers.comparability import refresh

    body = (
        "| Model | MRR@10 Dev | MRR@10 Eval |\n"
        "| :--- | ---: | ---: |\n"
        f"| A | 0 | {marker} |\n"
        f"| B | {marker} | {marker} |\n"
        "| C | .201 | .215 |"
    )
    source = Passage("span", "paper", "version", body, "", 0, {"page": 5})
    omitted = []
    filled, total = table_rows([source], "", ["MRR@10"], blanks=omitted)
    assert total == 3
    assert [r["cells"]["value"]["value"] for r in filled] == ["0", ".201", ".215"]
    assert len(omitted) == 3
    for row in omitted:
        value = row["cells"]["value"]
        assert value["status"] == "insufficient" and value["reason"] == "source_blank"
        assert not value["value"] and row["gaps"] == ["value"]
        proof = next(e for e in row["evidence"] if e["id"] == value["ref_ids"][0])
        assert proof["location"]["page"] == 5
        assert body[proof["start"] : proof["end"]] == proof["excerpt"] == marker
    report = {"rows": [*filled, *omitted]}
    refresh(report)
    assert len(report["comparisons"]) == 3
    assert not {r["id"] for r in omitted} & {
        pair[k] for pair in report["comparisons"] for k in ("left", "right")
    }
    # Losing a locator must not be allowed to leave a claim about a printed dash.
    row = omitted[0]
    row["evidence"] = []
    validate_row(row)
    assert row["cells"]["value"]["reason"] == "invalid_evidence"


def test_unrecognized_empty_cell_does_not_acquire_a_neighboring_value_or_dash():
    body = "| Model | MRR@10 Dev | MRR@10 Eval |\n| --- | --- | --- |\n| Foo | | 34.8 |"
    p = Passage("span", "paper", "version", body, "", 0, {"page": 4})
    markers = []
    rows, count = table_rows([p], "", ["MRR@10"], blanks=markers)
    assert not markers and count == 1 and rows[0]["cells"]["split"]["value"] == "Eval"
