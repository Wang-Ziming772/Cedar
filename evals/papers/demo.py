"""Offline end-to-end acceptance for three public papers in an isolated workspace."""

from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
from contextlib import nullcontext
from decimal import Decimal
from itertools import combinations
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.db.base import Base
from app.db.models import (
    Document,
    EvidenceSpan,
    KnowledgeBase,
    Partition,
    PartitionMember,
    User,
)
from app.db.session import async_session, engine
from app.verification.artifacts import (
    edit_revision,
    export_report,
    get_private_revision,
    revision_snapshot,
)
from app.verification.contracts import PaperComparisonCreate, RevisionEdit
from app.verification.engine import execute_verification
from app.verification.policy import PartitionEgressPolicy
from app.verification.runtime import VerificationWorker
from app.verification.sources import prepare_document_version, register_document
from app.verification.store import create_run, get_private_run
from evals.papers.corpus import LIBRARY, sha
from evals.papers.retrieval import benchmark_dir

PAPERS = ("monobert", "colbert", "monot5")
TASK = (
    "对比表 1 中 MS MARCO 的 BERT Large、BERT Base、ColBERT、T5-large 与 BM25，"
    "区分 Dev 和 Eval，检查转引分歧。"
)
USER = "cedar-review"
PARTITION = "public-research"
KB = "public-papers"


async def seed(cache: Path, papers=PAPERS, *, cloud: bool = False, migrate: bool = False) -> Path:
    folder = benchmark_dir()
    db_file = Path(make_url(settings.database_url).database or "").resolve()
    if (
        db_file.parent != folder
        or db_file.exists()
        or not settings.files_path.resolve().is_relative_to(folder)
    ):
        raise RuntimeError("An empty evaluation database is required.")
    if migrate:
        import asyncio

        from alembic.config import Config

        from alembic import command

        await asyncio.to_thread(command.upgrade, Config("alembic.ini"), "head")
    else:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    async with async_session() as db:
        db.add(User(id=USER, username=USER, display_name="Cedar Demo", password_hash="disabled"))
        await db.flush()
        db.add(Partition(id=PARTITION, name="公开论文演示", slug=PARTITION, created_by=USER))
        await db.flush()
        db.add(PartitionMember(user_id=USER, partition_id=PARTITION, role="owner"))
        db.add(
            PartitionEgressPolicy(
                partition_id=PARTITION,
                policy={
                    "allow_cloud": cloud,
                    "allow_web": False,
                    "allowed_knowledge_base_ids": [KB],
                },
            )
        )
        db.add(
            KnowledgeBase(
                id=KB,
                partition_id=PARTITION,
                name="信息检索论文",
                created_by=USER,
                embedding_model=settings.embedding_model,
                embedding_dimension=settings.embedding_dimension,
            )
        )
        await db.flush()
        for name in papers:
            meta = LIBRARY[name]
            data = (cache / f"{name}.pdf").read_bytes()
            if sha(data) != meta["sha256"]:
                raise RuntimeError("Unexpected PDF hash")
            relative = f"{PARTITION}/{KB}/{name}/{name}.pdf"
            path = settings.files_path / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            document = Document(
                id=name,
                partition_id=PARTITION,
                knowledge_base_id=KB,
                uploaded_by=USER,
                original_name=f"{name}-{meta['arxiv']}.pdf",
                stored_path=relative,
                mime_type="application/pdf",
                size_bytes=len(data),
                sha256=meta["sha256"],
                status="ready",
                page_count=meta["pages"],
            )
            db.add(document)
            await db.flush()
            await register_document(db, document)
            version = await prepare_document_version(db, PARTITION, name)
            assert version.active_build_id and version.status == "ready"
        await db.commit()
    return folder


async def run_task(request: dict) -> dict:
    async with async_session() as db:
        run = await create_run(
            db,
            PARTITION,
            USER,
            PaperComparisonCreate.model_validate(
                {"task_type": "paper_comparison", **request},
            ),
        )
        await db.commit()
        ident = run.id
    worker = VerificationWorker(async_session, execute_verification, concurrency=1)
    assert await worker.run_once()
    async with async_session() as db:
        run = await get_private_run(db, PARTITION, USER, ident)
        assert run.status == "completed", (run.status, run.error_code)
        return revision_snapshot(
            *await get_private_revision(
                db,
                PARTITION,
                USER,
                run.artifact_id,
                run.artifact_revision,
            )
        )


def validate_measurements(report: dict) -> dict:
    """Independent manual transcription of the three MRR@10 tables. Nulls are dashes."""

    def model_label(raw: str) -> str:
        # PDF text runs may omit spacing before a parenthesized bibliography.
        return re.sub(r"\s*\(", " (", unicodedata.normalize("NFKC", raw)).strip()

    gold = json.loads(Path(__file__).with_name("demo-cells.json").read_text(encoding="utf8"))
    expected = {}
    for name, sheet in gold.items():
        for model, *values in sheet["rows"]:
            for split, value in zip(sheet["splits"], values, strict=True):
                expected[name, model_label(model), split] = value
    present = {k: v for k, v in expected.items() if v is not None}
    ids, found = {}, {}
    blank = set()
    for row in report["rows"]:
        name = row["source_version_id"]
        cells = {k: cell["value"] for k, cell in row["cells"].items()}
        key = (name, model_label(cells["model"]), cells["split"])
        assert key in expected and key not in found and key not in blank, key
        assert cells["metric"] == "MRR" and cells["k"] == "10"
        assert cells["dataset"] == "MS MARCO"
        ref_id = row["cells"]["value"]["ref_ids"][0]
        ref = next(e for e in row["evidence"] if e["id"] == ref_id)
        assert ref["location"]["page"] == gold[name]["page"]
        assert ref["location"]["table_id"] == gold[name]["table"]
        if expected[key] is None:
            assert not cells["value"] and row["cells"]["value"]["status"] == "insufficient"
            assert ref["excerpt"] == "-" and row["cells"]["value"]["reason"] == "source_blank"
            blank.add(key)
            continue
        assert cells["value"] == present[key] and cells["unit"] == "原表分值"
        ids[row["id"]] = key
        found[key] = cells["value"]
    assert present == found
    assert blank == expected.keys() - present.keys()
    bad, checked, compared = [], 0, set()
    disagreements = set()
    for pair in report["comparisons"]:
        a, b = ids[pair["left"]], ids[pair["right"]]
        assert (a, b) not in compared and a != b
        compared.add((a, b))
        if pair["status"] == "discrepancy":
            disagreements.add((a[1], b[1], a[2], b[2]))
        calc = pair.get("calculation")
        if calc:
            checked += 1
            if (
                a[0] != b[0]
                or a[2] != b[2]
                or pair["scope"] != "column"
                or pair["status"] != "comparable"
                or Decimal(calc["value"]) != Decimal(present[b]) - Decimal(present[a])
                or [o["value"] for o in calc["operands"]] != [present[a], present[b]]
                or not all(o["ref_ids"] for o in calc["operands"])
            ):
                bad.append((a, b))
        else:
            assert pair["status"] != "comparable"
    assert compared == set(combinations(found, 2))
    assert disagreements == {
        ("KNRM (Xiong et al., 2017)", "KNRM", "Dev", "Dev"),
        ("BERT Large", "BERTlarge [25]", "Eval", "Eval"),
    }
    assert not bad and checked
    return {
        "expected_cells": len(present),
        "exact_cells": len(found),
        "blank_cells": len(blank),
        "pairs": len(compared),
        "calculations": checked,
        "invalid_calculations": len(bad),
        "unresolved_discrepancies": len(disagreements),
    }


async def demo(cache: Path, *, indexed: bool = False) -> None:
    from evals.papers.version_index import indexed_versions

    try:
        folder = await seed(cache)
        async with indexed_versions(PARTITION, list(PAPERS)) if indexed else nullcontext():
            await compare_and_recheck(folder, indexed)
    finally:
        await engine.dispose()


async def compare_and_recheck(folder: Path, indexed: bool) -> None:
    report = await run_task(
        {
            "client_request_id": "three-public-papers",
            "paper_source_version_ids": list(PAPERS),
            "goal": TASK,
            "metrics": ["MRR@10"],
        }
    )
    (folder / "comparison.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    for fmt in ("md", "csv"):
        (folder / f"comparison.{fmt}").write_text(
            export_report(report, fmt),
            encoding="utf-8",
            newline="",
        )
    print(report["summary"], report["comparison_counts"])
    gold = validate_measurements(report)
    if indexed:
        for name in PAPERS:
            rounds = report["coverage"][name].get("search_rounds")
            assert rounds and all(
                r["dense"] == r["sparse"] == r["rerank"] == "ok" for r in rounds
            ), (name, rounds)
    values = []
    refs = 0
    async with async_session() as db:
        by_id = {span.id: span for span in await db.scalars(select(EvidenceSpan))}
        for row in report["rows"]:
            cells = row["cells"]
            refs_by_id = {e["id"]: e for e in row["evidence"]}
            for info in cells.values():
                if info["status"] == "supported":
                    assert info["ref_ids"] and all(key in refs_by_id for key in info["ref_ids"])
            for item in refs_by_id.values():
                span = by_id[item["span_id"]]
                assert span.text[item["start"] : item["end"]] == item["excerpt"]
                assert (
                    item["source_version_id"] == row["source_version_id"] == span.source_version_id
                )
                assert item["parse_build_id"] == span.parse_build_id
                refs += 1
            value = cells["value"]
            if not value["ref_ids"]:
                print(row["source_version_id"], "unresolved")
                continue
            ref = refs_by_id[value["ref_ids"][0]]
            if value["reason"] == "source_blank":
                assert ref["bbox"] and ref["excerpt"] == "-" and not value["value"]
                continue
            assert ref["bbox"] and ref["excerpt"] == value["value"]
            reading = (
                row["source_version_id"],
                ref["location"]["page"],
                cells["model"]["value"],
                cells["split"]["value"],
                value["value"],
            )
            values.append(reading)
            print(*reading)
    assert ("monobert", 3, "BERT Large", "Eval", "35.8") in values
    assert ("colbert", 7, "BERTlarge [25]", "Eval", "35.9") in values
    assert ("monot5", 4, "+ T5-large", "development set", ".383") in values
    assert report["comparison_counts"]["comparable"] > 0
    assert report["comparison_counts"]["incomparable"] > 0
    assert report["comparison_counts"]["discrepancy"] > 0
    assert report["unresolved"] and report["quality"] == "partial"
    rows = report["rows"]
    assert len(list(csv.DictReader(io.StringIO(export_report(report, "csv"))))) == len(rows)
    assert all(p["scope"] == "column" for p in report["comparisons"] if p.get("calculation"))
    target = next(r for r in rows if r["cells"]["value"]["value"] == "35.8")
    async with async_session() as db:
        _, revision = await edit_revision(
            db,
            PARTITION,
            USER,
            report["artifact_id"],
            RevisionEdit.model_validate(
                {
                    "base_revision": 1,
                    "rows": [
                        {"id": target["id"], "cells": {"value": "98.7"}, "notes": "复查原表数值"},
                        {"id": rows[-1]["id"], "notes": "保留原始量纲"},
                    ],
                }
            ),
        )
        edited = revision.report
        await db.commit()
    assert not any(
        p.get("calculation") and target["id"] in (p["left"], p["right"])
        for p in edited["comparisons"]
    )
    reviewed = await run_task(
        {
            "client_request_id": "check-one",
            "parent_revision": {"artifact_id": report["artifact_id"], "revision": 2},
            "row_ids": [target["id"]],
        }
    )
    assert reviewed["revision"] == 3
    changes = reviewed["changes"]["modified"]
    assert changes == [target["id"]], changes
    original = next(r for r in reviewed["rows"] if r["id"] == target["id"])
    assert original["cells"]["value"]["value"] == "35.8" and original["notes"] == "复查原表数值"
    assert reviewed["rows"][-1]["notes"] == "保留原始量纲"
    result = {
        **gold,
        "indexed": indexed,
        "rows": len(rows),
        "measurements": len(values),
        "locations": refs,
        "revisions": 3,
        "rechecked": len(changes),
        "counts": report["comparison_counts"],
    }
    print(json.dumps(result))
    (folder / "demo-summary.json").write_text(json.dumps(result, indent=2), encoding="utf8")
