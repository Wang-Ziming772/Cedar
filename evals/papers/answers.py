"""Real, sequential, file-scoped answers on pinned public PDFs.

Run with evals.guarded --cloud. Default to the two development smoke cases.
--indexed additionally requires --services. The labels are never added to
the prompt. Checks below cover evidence location, not semantic correctness.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from starlette.requests import Request

from app.agent.graph import build_graph
from app.agent.service import AgentService
from app.api.deps import PartitionScope
from app.core.config import settings
from app.core.errors import VectorStoreUnavailableError
from app.db.models import Conversation, Document, Message
from app.db.models.conversation import ConversationKnowledgeBase
from app.db.session import async_session, engine
from app.ingestion.indexer import Indexer
from app.retrieval.dense import DenseRetriever
from app.retrieval.fusion import HybridRetriever
from app.retrieval.sparse import FTSIndex
from app.verification.policy import legacy_egress
from app.verification.sources import get_span
from evals.papers.corpus import DEFAULT_CACHE, EXTENSION, GOLD, LIBRARY, Paper, cases, clean, sha
from evals.papers.demo import KB, PARTITION, USER, seed
from evals.papers.retrieval import benchmark_dir, chunks_for_sparse, require_services

EFFORT = "high"
SMOKE = ["monobert-1", "monobert-5"]


def selection(split: str, only: str | None) -> list[dict]:
    available = {r["id"]: r for r in cases(split)}
    if only:
        ids = only.split(",")
    elif split == "dev":
        ids = SMOKE
    elif split == "extension":
        ids = list(available)
    else:
        # Register the first positive and the sole unanswerable item per family.
        ids = [key for key in available if key.endswith(("-1", "-5"))]
    if not ids or len(set(ids)) != len(ids) or not set(ids) <= set(available):
        raise ValueError("Select distinct cases in the requested split")
    return [available[key] for key in ids]


class SparseOnly:
    """Simulate a dense outage explicitly in the smoke test. No weights are opened."""

    async def retrieve(self, **kwargs):
        raise VectorStoreUnavailableError("Controlled FTS-only evaluation")

    async def retrieve_adjacent_chunks(self, **kwargs):
        return []


class Observe:
    """Read a completed graph result without modifying prompts or model outputs."""

    def __init__(self, graph: Any):
        self.graph = graph
        self.state: dict = {}

    async def ainvoke(self, *args, **kwargs):
        self.state = {}
        self.state = await self.graph.ainvoke(*args, **kwargs)
        return self.state


async def prepare(
    folder: Path,
    papers: dict[str, Paper],
    client: Any,
) -> HybridRetriever:
    fts = FTSIndex(folder / "answer.fts5")
    indexer = Indexer(qdrant_client=client, fts_index=fts) if client else None
    for name, paper in papers.items():
        chunks = await paper.chunks()
        if indexer:
            async with async_session() as db:
                doc = await db.get(Document, name)
                assert doc and doc.partition_id == PARTITION and doc.knowledge_base_id == KB
                count = await indexer.index_document(doc, chunks)
                if count != len(chunks):
                    raise ValueError("Incomplete index")
        else:
            fts.upsert_document(
                PARTITION,
                KB,
                name,
                chunks_for_sparse(name, chunks, partition=PARTITION, kb=KB),
            )
        if not chunks or fts.count(PARTITION, KB, name) != len(chunks):
            raise ValueError("Unexpected FTS index size")
    return HybridRetriever(
        dense_retriever=DenseRetriever(qdrant_client=client) if client else SparseOnly(),
        fts_index=fts,
        session_factory=async_session,
    )


async def new_conversation(key: str) -> None:
    async with async_session() as db:
        db.add(
            Conversation(
                id=key,
                partition_id=PARTITION,
                created_by=USER,
                title=key,
                retrieval_mode="documents",
            )
        )
        await db.flush()
        db.add(ConversationKnowledgeBase(conversation_id=key, knowledge_base_id=KB))
        await db.commit()


async def verify_quote(db, paper: Paper, ref: dict) -> dict:
    """Reopen the live spans behind this citation, checking page, build and offsets."""
    quote = ref.get("quote") or ""
    page = ref.get("page")
    if ref.get("document_id") != paper.name or ref.get("source_type") != "document":
        raise ValueError("Cross-document or external citation")
    found = bool(quote.strip()) and clean(quote) in paper.pages.get(page, "")
    anchors = ref.get("anchors") or []
    ids = anchors or ([{"span_id": ref["span_id"]}] if ref.get("span_id") else [])
    parts = []
    for loc in ids:
        span = await get_span(db, PARTITION, loc["span_id"], user_id=USER)
        if (
            span.source_version_id != paper.name
            or span.parse_build_id != ref.get("parse_build_id")
            or span.locator.get("page") != page
            or sha(span.text.encode()) != span.sha256
        ):
            raise ValueError("Incorrect span locator")
        start = loc.get("start", 0)
        end = loc.get("end", len(span.text))
        if not 0 <= start < end <= len(span.text):
            raise ValueError("Span outside original text")
        parts.append(span.text[start:end])
    anchored = bool(parts) and clean(" ".join(parts)) == clean(quote)
    return {
        "key": ref["source_id"],
        "page": page,
        "on_page": found,
        "exact_span": anchored,
        "quote_sha256": sha(quote.encode()),
    }


def hits(paper: Paper, case: dict, items: list[dict]) -> dict:
    groups = {}
    pages = []
    for index, item in enumerate(items, 1):
        if item.get("document_id") != paper.name:
            raise ValueError("Unexpected file in scoped answer")
        page = item.get("page")
        pages.append(page)
        for anchor in paper.matches(
            case, page=page, text=item.get("content") or item.get("quote") or ""
        ):
            groups.setdefault(anchor, []).append(item.get("source_id") or f"S{index}")
    return {"pages": pages, "anchors": groups}


def generated_context(row: dict) -> dict:
    """A retained excerpt did not reach generation if the graph ended at the grade gate."""
    if "generate_answer" not in row.get("nodes", []):
        return {"pages": [], "anchors": {}}
    return row.get("final_evidence", {})


async def answer(
    service: AgentService,
    observe: Observe,
    paper: Paper,
    case: dict,
    *,
    follow_up: bool = False,
) -> dict:
    key = case["id"]
    if not follow_up:
        await new_conversation(key)
    question = (
        case["question"]
        if not follow_up
        else (
            "请追溯你刚才给出的 Eval 分数。它在原论文第几页、哪个表、哪一行？"
            "请附该行原文，别把开发集分数当作 Eval。"
        )
    )
    request = Request({"type": "http", "headers": [], "path_params": {"conversation_id": key}})
    scope = PartitionScope(USER, PARTITION, "owner")
    start = time.perf_counter()
    async with async_session() as db, asynccontextmanager(legacy_egress)(request, scope, db):
        result = await service.run(
            user_id=USER,
            partition_id=PARTITION,
            conversation_id=key,
            user_message=question,
            client_request_id=key + ("-follow" if follow_up else "-initial"),
            knowledge_base_ids=[KB],
            retrieval_mode="documents",
            reasoning_effort=EFFORT,
            document_ids=[paper.name],
        )
    duration = round(time.perf_counter() - start, 3)
    state = observe.state
    async with async_session() as db:
        history = list(
            await db.scalars(
                select(Message)
                .where(Message.conversation_id == key, Message.role == "assistant")
                .order_by(Message.created_at)
            )
        )
        if len(history) != (2 if follow_up else 1):
            raise ValueError("Missing or duplicate assistant message")
        last = history[-1]
        if last.content != result["answer"] or not last.content.strip():
            raise ValueError("Mismatch between live and persisted answers")
        refs = last.citations_json or []
        trace = last.trace_json or {}
        if [c["source_id"] for c in refs] != [c["source_id"] for c in result["citations"]]:
            raise ValueError("Persisted references do not match the live answer")
        quotes = [await verify_quote(db, paper, ref) for ref in refs]
    path = trace.get("evidence_path") or {}
    checks = trace.get("fact_checks") or []
    nodes = [s["node"] for s in result["trace"]]
    retained = hits(paper, case, state.get("relevant_evidence") or [])
    return {
        "seconds": duration,
        "reply": result["answer"],
        "answer_sha256": sha(result["answer"].encode()),
        "quotes": quotes,
        "retrieved": hits(paper, case, state.get("document_evidence") or []),
        "final_evidence": generated_context({"nodes": nodes, "final_evidence": retained}),
        "cited": hits(paper, case, refs),
        "checks": checks,
        "path": path,
        "nodes": nodes,
        "fallback": any("fallback" in str(s.get("result", "")) for s in result["trace"]),
        "no_web": not state.get("web_evidence"),
    }


def summarize(rows: list[dict]) -> dict:
    good = [row for row in rows if not row.get("failure")]
    positives = [row for row in rows if row["required"] and not row.get("follow_up")]
    quotes = [q for row in good for q in row["quotes"]]
    return {
        "runs": len(rows),
        "failed": {r["id"]: r["failure"] for r in rows if r.get("failure")},
        "unanswerable_for_review": [r["id"] for r in rows if not r["required"]],
        "positive": len(positives),
        "required": sum(row["required"] for row in positives),
        "located": {
            stage: sum(
                len(
                    (
                        generated_context(row) if stage == "final_evidence" else row.get(stage, {})
                    ).get("anchors", {})
                )
                for row in positives
            )
            for stage in ("retrieved", "final_evidence", "cited")
        },
        "checks_by_application": Counter(c["status"] for r in good for c in r["checks"]),
        "citations": len(quotes),
        "citations_on_page": sum(q["on_page"] for q in quotes),
        "citations_exact_spans": sum(q["exact_span"] for q in quotes),
        "all_local_sources": all(r["no_web"] for r in good) if good else None,
    }


async def run(cache: Path, split: str, only: str | None, *, indexed: bool, follow: bool) -> None:
    folder = benchmark_dir()
    if (
        settings.deepseek_api_key.get_secret_value() == "offline"
        or urlsplit(settings.deepseek_base_url).hostname != "api.deepseek.com"
        or not settings.deepseek_base_url.startswith("https://")
        or settings.ollama_intent_router_enabled
        or (not indexed and settings.reranker_provider != "none")
    ):
        raise RuntimeError("Use the cloud guard with the official model and no local routing")
    selected = selection(split, only)
    by_name = dict.fromkeys(c["paper"] for c in selected)
    if follow and not any(c["id"] == "monobert-1" for c in selected):
        raise ValueError("The follow-up belongs to monobert-1")
    if indexed:
        require_services()
    papers = {name: Paper.load(cache, name) for name in by_name}
    for case in selected:
        papers[case["paper"]].check(case)
    rows = []
    client = None
    config = {
        "model": settings.deepseek_model,
        "effort": EFFORT,
        "mode": "documents",
        "timeout": settings.request_timeout_seconds,
        "context": settings.max_context_tokens,
        "answer": settings.max_answer_tokens,
        "gold": sha((EXTENSION if split == "extension" else GOLD).read_bytes()),
        "indexed": indexed,
        "dense": settings.embedding_model if indexed else None,
        "reranker": settings.reranker_model if indexed else None,
        "paper_sha256": {name: LIBRARY[name]["sha256"] for name in papers},
        "target": [c["id"] for c in selected],
        "follow": follow,
    }
    try:
        await seed(cache, papers=by_name, cloud=True)
        if indexed:
            from qdrant_client import AsyncQdrantClient

            client = AsyncQdrantClient(location=":memory:")
        retriever = await prepare(folder, papers, client)
        observed = Observe(
            build_graph(
                db_session_factory=async_session,
                hybrid_retriever=retriever,
                web_search_service=None,
            )
        )
        service = AgentService(observed, async_session)
        for case in selected:
            repeat = follow and case["id"] == "monobert-1"
            for is_follow in [False, True] if repeat else [False]:
                row = {
                    "id": case["id"] + ("-follow" if is_follow else ""),
                    "required": len(case["evidence"]),
                    "follow_up": is_follow,
                }
                try:
                    row.update(
                        await answer(
                            service,
                            observed,
                            papers[case["paper"]],
                            case,
                            follow_up=is_follow,
                        )
                    )
                except Exception as exc:
                    row["failure"] = type(exc).__name__
                finally:
                    rows.append(row)
                    with (folder / "answers.jsonl").open("a", encoding="utf-8") as out:
                        out.write(json.dumps(row, ensure_ascii=False) + "\n")
                    print(
                        row["id"],
                        row.get("failure", "ok"),
                        row.get("seconds"),
                        len(row.get("quotes", [])),
                        flush=True,
                    )
                if "failure" in row:
                    if sum("failure" in r for r in rows) >= 2:
                        raise RuntimeError("Stopping after two failures")
                    break
    finally:
        if client is not None:
            await client.close()
        await engine.dispose()
        summary = {**config, **summarize(rows)}
        summary["missing"] = sorted(set(config["target"]) - {r["id"] for r in rows})
        (folder / "answers-summary.json").write_text(
            json.dumps(summary, indent=2),
            encoding="utf-8",
        )
    if summary["failed"] or summary["missing"] or not summary["all_local_sources"]:
        raise RuntimeError("Incomplete or out-of-scope answer evaluation")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", default="dev", choices=("dev", "holdout", "extension"))
    parser.add_argument("--only", help="Comma-separated IDs to select")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--indexed", action="store_true")
    parser.add_argument("--follow", action="store_true")
    parser.add_argument("--live", action="store_true", required=True)
    args = parser.parse_args()
    await run(args.cache, args.split, args.only, indexed=args.indexed, follow=args.follow)


if __name__ == "__main__":
    asyncio.run(main())
