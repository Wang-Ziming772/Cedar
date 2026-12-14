"""Same-corpus retrieval ablation. Gold labels are consumed only by scoring."""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from typing import Any

from langchain_core.documents import Document

from app.core.config import settings
from app.retrieval.fusion import RRF, admit_candidates, select_coverage, unique_ordered
from app.retrieval.reranker import CANDIDATE_LIMIT, reranker
from app.retrieval.sparse import FTSIndex, SparseRetriever
from evals.papers.corpus import GOLD, MANIFEST, Paper, cases, sha

K = 8
CONTROLS = (
    ("rrf", "reranked"),
    ("legacy_cap4", "selected8"),
    ("selected8", "with_neighbors"),
)


def receipt(paper: Paper, case: dict, hits: list[Document]) -> dict:
    ranks: dict[int, int] = {}
    pages = []
    target_pages = {anchor[0] for anchor in case["evidence"]}
    page_ranks: dict[int, int] = {}
    for rank, hit in enumerate(hits, 1):
        page = hit.metadata["page"]
        pages.append([page, hit.metadata["chunk_index"]])
        if hit.metadata["document_id"] != paper.name:
            continue
        if page in target_pages:
            page_ranks.setdefault(page, rank)
        for anchor in paper.matches(case, page=page, text=hit.page_content):
            ranks.setdefault(anchor, rank)
    return {
        "chunks": pages,
        "groups": ranks,
        "first": min(ranks.values(), default=None),
        "pages": page_ranks,
        "page_first": min(page_ranks.values(), default=None),
    }


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    return round(sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)], 2)


def summarize(rows: list[dict]) -> dict:
    output = {}
    for split in sorted({row["split"] for row in rows}):
        subset = [r for r in rows if r["split"] == split]
        positives = [r for r in subset if r["required"]]
        if not positives:
            continue
        metrics = {}
        total = sum(r["required"] for r in positives)
        for stage in sorted({s for r in positives for s in r.get("stages", {})}):
            items = [r.get("stages", {}).get(stage, {}) for r in positives]
            ranks = [item.get("first") for item in items]
            covered = [len(item.get("groups", {})) for item in items]
            metrics[stage] = {
                "positive": len(positives),
                "page_hit_count": sum(bool(item.get("page_first")) for item in items),
                "hits_examined": sum(len(item.get("chunks", [])) for item in items),
                "hit_count": sum(bool(n) for n in ranks),
                "hit_rate": round(sum(bool(n) for n in ranks) / len(ranks), 5),
                "mrr": round(sum(1 / n for n in ranks if n) / len(ranks), 5),
                "all_groups": sum(
                    n == row["required"] for n, row in zip(covered, positives, strict=True)
                ),
                "covered": sum(covered),
                "anchors": total,
                "coverage": round(sum(covered) / total, 5),
            }
        durations = {}
        for name in sorted({key for r in subset for key in r.get("ms", {})}):
            values = [r["ms"][name] for r in subset if name in r.get("ms", {})]
            durations[name] = {
                "n": len(values),
                "p50": percentile(values, 0.5),
                "p95": percentile(values, 0.95),
            }
        output[split] = {
            "metrics": metrics,
            "latency_ms": durations,
            "failed": [row["id"] for row in subset if row.get("failure")],
            "transitions": {
                f"{a}_to_{b}": {
                    direction: [
                        row["id"] for row in positives if row.get("changes", {}).get(b) == direction
                    ]
                    for direction in ("gained", "lost", "improved", "worse")
                }
                for a, b in CONTROLS
                if a in metrics and b in metrics
            },
            "changes": {
                name: [
                    r["id"]
                    for r in positives
                    if r.get("changes", {}).get("reranked", r.get("rerank_change")) == name
                ]
                for name in ("gained", "lost", "improved", "worse")
            },
        }
    return output


def chunks_for_sparse(
    name: str,
    chunks: list[dict],
    *,
    partition: str = "sandbox",
    kb: str = "corpus",
) -> list[dict]:
    from app.ingestion.indexer import _make_chunk_point_id

    output = []
    for chunk in chunks:
        digest = sha(chunk["content"].encode())
        point = _make_chunk_point_id(
            partition_id=partition,
            document_id=name,
            chunk_index=chunk["chunk_index"],
            content_sha256=digest,
        )
        output.append(
            {
                **chunk,
                "partition_id": partition,
                "knowledge_base_id": kb,
                "document_id": name,
                "chunk_id": point,
                "content_sha256": digest,
            }
        )
    return output


def benchmark_dir() -> Path:
    if "CEDAR_EVAL_DIR" not in os.environ:
        raise RuntimeError("Use python -m evals.guarded. Do not run this against a live workspace.")
    folder = Path(os.environ["CEDAR_EVAL_DIR"]).resolve()
    if folder != Path(settings.data_dir).resolve() or settings.qdrant_url != "http://127.0.0.1:1":
        raise ValueError("Missing isolated settings.")
    return folder


def require_services() -> None:
    if settings.embedding_provider == "none" or settings.reranker_provider == "none":
        raise RuntimeError("Configure both retrieval services and use --services for this run.")


async def _after_rerank(
    case: dict,
    paper: Paper,
    ranked: list[Document],
    dense: Any,
) -> dict:
    """Compare quotas at a fixed rank order, assuming all selected chunks pass grading."""
    from app.agent.nodes import _docs_to_evidence, _ensure_document_structure_coverage
    from app.agent.prompts import ANSWER_PROMPT
    from app.llm.token_budget import TokenBudget

    name = paper.name
    keep = select_coverage(ranked, [name], K)
    selected = _docs_to_evidence(keep)
    adjacent = await dense.retrieve_adjacent_chunks(
        anchors=[dict(item) for item in selected],
        partition_id="sandbox",
        knowledge_base_ids=["corpus"],
        document_ids=[name],
    )
    expanded, _ = _ensure_document_structure_coverage(
        selected, [*selected, *_docs_to_evidence(adjacent)]
    )
    lookup = {doc.metadata["chunk_id"]: doc for doc in [*adjacent, *keep]}

    def fit(items, **kwargs) -> list[Document]:
        fitted, _ = TokenBudget.fit_evidence_within_budget(
            case["question"],
            items,
            ANSWER_PROMPT,
            target_document_ids=[name],
            **kwargs,
        )
        return [lookup[e["chunk_id"]] for e in fitted]

    return {
        "legacy_cap4": receipt(paper, case, fit(selected, max_chunks_per_document=4)),
        "selected8": receipt(paper, case, fit(selected)),
        "with_neighbors": receipt(paper, case, fit(expanded)),
    }


def _change(before: int | None, after: int | None) -> str:
    if before == after:
        return "same"
    if before is None:
        return "gained"
    if after is None:
        return "lost"
    return "improved" if after < before else "worse"


async def run(cache: Path, split: str, *, full: bool, only: str | None = None) -> None:
    from app.retrieval.dense import DenseRetriever

    folder = benchmark_dir()
    if full:
        require_services()
    index = FTSIndex(folder / "paper.fts5")
    sparse = SparseRetriever(index)
    client = dense = indexer = None
    if full:
        from qdrant_client import AsyncQdrantClient

        from app.ingestion.indexer import Indexer

        client = AsyncQdrantClient(location=":memory:")
        indexer = Indexer(qdrant_client=client, fts_index=index)
        dense = DenseRetriever(qdrant_client=client)
    rows = []
    papers = {}
    chunk_counts = {}
    target = [case for case in cases(split) if only is None or case["id"] in only.split(",")]
    if not target:
        raise ValueError("No matching paper cases.")
    started = time.perf_counter()
    indexed = None
    try:
        for name, spec in MANIFEST.items():
            group = [case for case in target if case["paper"] == name]
            if not group:
                continue
            paper = Paper.load(cache, name)
            chunks = await paper.chunks()
            chunk_counts[name] = len(chunks)
            papers[name] = (paper, group, spec)
            if indexer is None:
                index.upsert_document("sandbox", "corpus", name, chunks_for_sparse(name, chunks))
            else:
                from app.db.models.document import Document as StoredDocument

                await indexer.index_document(
                    StoredDocument(
                        id=name,
                        partition_id="sandbox",
                        knowledge_base_id="corpus",
                        original_name=name + ".pdf",
                    ),
                    chunks,
                )
            print(name, len(chunks), "chunks loaded", flush=True)
        # FTS5 uses corpus-wide statistics even for filtered searches. Finish
        # all writes first, so every query sees exactly the same collection.
        indexed = time.perf_counter()
        for name, (paper, group, spec) in papers.items():
            for case in group:
                paper.check(case)
                call = {
                    "queries": [case["question"]],
                    "partition_id": "sandbox",
                    "knowledge_base_ids": ["corpus"],
                    "document_ids": [name],
                    "top_k": settings.retrieval_top_k,
                }
                ms: dict[str, float] = {}
                stages: dict[str, dict] = {}
                row: dict[str, Any] = {
                    "id": case["id"],
                    "split": spec["split"],
                    "paper": name,
                    "required": len(case["evidence"]),
                    "ms": ms,
                    "stages": stages,
                }
                try:
                    start = time.perf_counter()
                    sparse_hits = await sparse.retrieve(**call)
                    ms["fts5"] = round(1000 * (time.perf_counter() - start), 2)
                    stages["fts5_pool"] = receipt(paper, case, sparse_hits)
                    stages["fts5"] = receipt(paper, case, sparse_hits[:K])
                    if dense is not None:
                        start = time.perf_counter()
                        dense_hits = await dense.retrieve(**call)
                        ms["dense"] = round(1000 * (time.perf_counter() - start), 2)
                        stages["dense_pool"] = receipt(paper, case, dense_hits)
                        stages["dense"] = receipt(paper, case, dense_hits[:K])
                        start = time.perf_counter()
                        all_fused = RRF.fuse(dense_hits, sparse_hits)
                        fused = admit_candidates(
                            all_fused,
                            [name],
                            call["queries"],
                            min(2 * settings.retrieval_top_k, CANDIDATE_LIMIT),
                        )
                        ms["fusion"] = round(1000 * (time.perf_counter() - start), 2)
                        stages["raw_rrf"] = receipt(paper, case, all_fused[:K])
                        stages["pool"] = receipt(paper, case, fused)
                        stages["rrf"] = receipt(paper, case, fused[:K])
                        start = time.perf_counter()
                        order = await reranker.order(
                            case["question"],
                            [
                                "\n".join(
                                    filter(None, (doc.metadata.get("section"), doc.page_content))
                                )
                                for doc in fused
                            ],
                        )
                        if getattr(order, "status", None) != "ok":
                            raise RuntimeError("Reranker did not run.")
                        ms["rerank"] = round(1000 * (time.perf_counter() - start), 2)
                        ranked = [fused[i] for i in order]
                        stages["reranked"] = receipt(paper, case, ranked[:K])
                        unique = unique_ordered(fused, order, scored=True)
                        start = time.perf_counter()
                        stages.update(await _after_rerank(case, paper, unique, dense))
                        ms["context_controls"] = round(1000 * (time.perf_counter() - start), 2)
                        row["changes"] = {
                            b: _change(stages[a]["first"], stages[b]["first"]) for a, b in CONTROLS
                        }
                        row["rerank_change"] = row["changes"]["reranked"]
                        row["group_changes"] = {
                            b: {
                                "gained": sorted(
                                    set(stages[b]["groups"]) - set(stages[a]["groups"])
                                ),
                                "lost": sorted(set(stages[a]["groups"]) - set(stages[b]["groups"])),
                            }
                            for a, b in CONTROLS
                        }
                except Exception as exc:
                    row["failure"] = type(exc).__name__
                finally:
                    rows.append(row)
                    with (folder / "paper-rows.jsonl").open("a", encoding="utf-8") as f:
                        f.write(json.dumps(row) + "\n")
                print(case["id"], ms, row.get("failure", "ok"), flush=True)
                if sum("failure" in record for record in rows) >= 2:
                    raise RuntimeError("Stopping after two errors.")
    finally:
        if client is not None:
            await client.close()
        report = {
            "gold": sha(GOLD.read_bytes()),
            "full": full,
            "scope": "one specified document, raw query, no LLM grading",
            "target_cases": [row["id"] for row in target],
            "missing": sorted({r["id"] for r in target} - {r["id"] for r in rows}),
            "index_seconds": round(indexed - started, 2) if indexed else None,
            "candidate_limit": min(2 * settings.retrieval_top_k, CANDIDATE_LIMIT),
            "cutoffs": {
                "fts5_pool": settings.retrieval_top_k,
                "dense_pool": settings.retrieval_top_k,
                "pool": min(2 * settings.retrieval_top_k, CANDIDATE_LIMIT),
                "fts5": K,
                "dense": K,
                "raw_rrf": K,
                "rrf": K,
                "reranked": K,
                "legacy_cap4": 4,
                "selected8": K,
                "with_neighbors": K + 1,
            },
            "chunks": chunk_counts,
            "duration": round(time.perf_counter() - started, 2),
            "settings": {
                key: getattr(settings, key)
                for key in (
                    "chunk_size",
                    "chunk_overlap",
                    "retrieval_top_k",
                    "retrieval_rrf_k",
                    "rerank_top_n",
                    "reranker_batch_size",
                    "embedding_batch_size",
                    "embedding_model",
                    "reranker_model",
                    "embedding_dimension",
                )
            },
            "results": summarize(rows),
        }
        (folder / "paper-summary.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    if any(row.get("failure") for row in rows):
        raise RuntimeError("One or more cases failed. See paper-rows.jsonl.")
