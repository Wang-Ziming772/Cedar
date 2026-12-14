"""End-to-end technical verification against fixed public manuals, never a live workspace.

The default runs only the deterministic comparison. With both --cloud on the outer
guard and --live here, the normal verification worker uses DeepSeek. The official
URL is replayed from the exact dated fixture, not from the current website.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import select

from app.core.config import settings
from app.db.models import Document, EvidenceSpan
from app.db.session import async_session, engine
from app.verification.artifacts import get_private_revision, revision_snapshot
from app.verification.contracts import RunCreate
from app.verification.engine import execute_verification
from app.verification.policy import PartitionEgressPolicy
from app.verification.runtime import VerificationWorker
from app.verification.sources import prepare_document_version, register_document
from app.verification.store import create_run, get_private_run, run_snapshot
from app.web_search.base import FetchedPage
from evals.papers.corpus import DEFAULT_CACHE
from evals.papers.demo import KB, PARTITION, USER, seed
from evals.papers.version_index import indexed_versions
from evals.workbench import ROOT, digest, load_cases, normalize, validation

REPRESENTATIVE = ("sqlite-py-default", "pandas-cow", "go-loop")
MANIFEST = json.loads((ROOT / "snapshots.json").read_text(encoding="utf-8"))


def source(key: str) -> tuple[dict, bytes]:
    info = MANIFEST[key]
    root = (ROOT / "sources").resolve()
    path = (root / info["file"]).resolve()
    if path.parent != root:
        raise ValueError("Expected a named public fixture")
    data = path.read_bytes()
    if digest(data) != info["sha256"]:
        raise ValueError("A public manual has changed")
    return info, data


async def manuals(families: list[str]) -> None:
    async with async_session() as db:
        policy = await db.scalar(
            select(PartitionEgressPolicy).where(PartitionEgressPolicy.partition_id == PARTITION)
        )
        if policy is None:
            raise ValueError("Missing sandbox policy")
        policy.policy = {
            **policy.policy,
            "allow_web": True,
            "allowed_domains": ["docs.python.org"],
        }
        for family in dict.fromkeys(families):
            for role in ("old", "new"):
                key = f"{family}-{role}"
                info, data = source(key)
                relative = f"{PARTITION}/{KB}/{key}/{key}.md"
                path = settings.files_path / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                doc = Document(
                    id=key,
                    partition_id=PARTITION,
                    knowledge_base_id=KB,
                    uploaded_by=USER,
                    original_name=f"{key}.md",
                    stored_path=relative,
                    mime_type="text/markdown",
                    size_bytes=len(data),
                    sha256=info["sha256"],
                    status="ready",
                )
                db.add(doc)
                await db.flush()
                await register_document(db, doc)
                version = await prepare_document_version(db, PARTITION, key)
                if not version.active_build_id or version.status != "ready":
                    raise RuntimeError(f"Could not freeze {key}")
        await db.commit()


class FrozenPages:
    async def fetch(self, url: str, *, authorize_url, allow_pdf: bool) -> FetchedPage:
        key = "sqlite_python-official"
        info, raw = source(key)
        if url != info["url"]:
            raise ValueError("Unexpected URL outside the official fixture")
        await authorize_url(url)
        return FetchedPage(
            url=url,
            final_url=info["final_url"],
            title=key,
            content=raw.decode("utf8"),
            content_length=len(raw),
            mime_type="text/plain",
            fetched_at=datetime.fromisoformat(info["retrieved_at"]),
        )


def request(case: dict, family: dict, *, cloud: bool) -> RunCreate:
    key = case["family"]
    return RunCreate(
        client_request_id=str(uuid4()),
        old_source_version_id=f"{key}-old",
        new_source_version_id=f"{key}-new",
        old_label=family["versions"][0],
        new_label=family["versions"][1],
        goal=case["goal"],
        allow_cloud=cloud,
        web_policy={"official_urls": [family["official"]]} if family.get("official") else None,
    )


async def audit(db, case: dict, report: dict) -> dict:
    """Test identity, role, pinned build, and quote. Never infer entailment from overlap."""
    refs = [e for row in report["rows"] for e in row.get("evidence", [])]
    spans = {
        span.id: span
        for span in await db.scalars(
            select(EvidenceSpan).where(EvidenceSpan.id.in_({e["span_id"] for e in refs}))
        )
    }
    approved = {(s["role"], s["source_version_id"], s["build_id"]) for s in report["sources"]}
    valid = 0
    anchors = set()
    for ref in refs:
        span = spans.get(ref["span_id"])
        if (
            not span
            or not ref.get("excerpt")
            or ref["source_version_id"] != span.source_version_id
            or (ref["role"], span.source_version_id, span.parse_build_id) not in approved
            or ref["excerpt"] not in span.text
            or digest(span.text.encode("utf8")) != span.sha256
        ):
            continue
        valid += 1
        for n, entry in enumerate(case["gold"], 1):
            role, anchor, _, _ = entry.split("|", 3)
            if ref["role"] == role and normalize(anchor) in normalize(ref["excerpt"]):
                anchors.add(n)
    return {
        "rows": len(report["rows"]),
        "supported_rows": sum(row["status"] == "supported" for row in report["rows"]),
        "quote_checks": len(refs),
        "exact_quotes": valid,
        "gold_anchors": sorted(anchors),
        "gold_size": len(case["gold"]),
        "searches": {
            role: [
                {k: v for k, v in receipt.items() if k != "rows"}
                for receipt in report["coverage"].get(role, {}).get("search_rounds", [])
            ]
            for role in ("old", "new")
        },
    }


async def test_case(folder: Path, case: dict, family: dict, cloud: bool) -> dict:
    start = time.monotonic()
    async with async_session() as db:
        run = await create_run(db, PARTITION, USER, request(case, family, cloud=cloud))
        await db.commit()
        run_id = run.id
    worker = VerificationWorker(async_session, execute_verification, concurrency=1)
    with patch("app.verification.web_source.SafeWebFetcher", FrozenPages):
        if not await worker.run_once():
            raise RuntimeError("Expected a runnable verification")
    async with async_session() as db:
        run = await get_private_run(db, PARTITION, USER, run_id)
        state = run_snapshot(run)
        stats = {
            "id": case["id"],
            "status": run.status,
            "error": run.error_code,
            "stop": run.stop_reason,
            "quality": run.quality,
            "seconds": round(time.monotonic() - start, 2),
            "used": state["budget"]["used"],
            "unknown_calls": state["budget"].get("unknown_external_calls", 0),
        }
        if run.artifact_id:
            report = revision_snapshot(
                *await get_private_revision(
                    db,
                    PARTITION,
                    USER,
                    run.artifact_id,
                    run.artifact_revision,
                )
            )
            stats.update(await audit(db, case, report))
            (folder / f"{case['id']}.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2),
                encoding="utf8",
            )
        return stats


async def run(ids: list[str], live: bool, indexed: bool = False) -> None:
    if live and (
        settings.deepseek_api_key.get_secret_value() == "offline"
        or urlsplit(settings.deepseek_base_url).hostname != "api.deepseek.com"
        or not settings.deepseek_base_url.startswith("https://")
    ):
        raise ValueError("Expected --cloud and the configured official model endpoint")
    data = load_cases()
    validation(data)
    cases = {c["id"]: c for c in data["cases"]}
    folder = await seed(DEFAULT_CACHE, papers=(), cloud=live)
    families = [cases[key]["family"] for key in ids]
    await manuals(families)
    versions = [f"{family}-{role}" for family in families for role in ("old", "new")]
    async with indexed_versions(PARTITION, versions) if indexed else nullcontext():
        await evaluate(ids, live, indexed, folder, data, cases)
    if not indexed and "sentence_transformers" in sys.modules:
        raise RuntimeError("Frozen-text verification must not load local models")


async def evaluate(ids, live, indexed, folder, data, cases):
    result = {
        "model": settings.deepseek_model if live else None,
        "corpus": "indexed-snapshots" if indexed else "frozen-text",
        "cases": [],
    }
    for key in ids:
        case = cases[key]
        info = await test_case(folder, case, data["families"][case["family"]], live)
        result["cases"].append(info)
        print(json.dumps(info, ensure_ascii=False), flush=True)
        (folder / "technical.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8"
        )
        if (
            info["status"] != "completed"
            or info.get("quote_checks") != info.get("exact_quotes")
            or info["unknown_calls"]
        ):
            raise RuntimeError("Incomplete verification. Check the saved case before another run.")
        if indexed and live:
            for role in ("old", "new"):
                receipts = info["searches"][role]
                if not receipts or any(
                    round_.get("dense") != "ok"
                    or round_.get("sparse") not in {"ok", "empty"}
                    or round_.get("rerank") != "ok"
                    and round_.get("candidates", 0) > 1
                    for round_ in receipts
                ):
                    raise RuntimeError("An indexed branch was skipped or degraded")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", choices=REPRESENTATIVE)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--indexed", action="store_true")
    args = parser.parse_args()
    try:
        await run([args.only] if args.only else list(REPRESENTATIVE), args.live, args.indexed)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
