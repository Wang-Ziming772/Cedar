"""Small retrieval receipts. Never serialize a prompt, text, filename or error payload."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from typing import Any

from langchain_core.documents import Document

from app.core.errors import AppError
from app.retrieval.ranking import chunk_key


class RetrievalUnavailableError(AppError):
    code = "RETRIEVAL_UNAVAILABLE"
    status_code = 503
    message = "文档检索暂时不可用。请检查向量与全文索引后重试。"


class RetrievalBatch(list[Document]):
    """A normal document list plus per-request statistics (including empty results)."""

    def __init__(self, docs: Iterable[Document], report: dict[str, Any]) -> None:
        super().__init__(docs)
        self.report = report


def short_key(value: object) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()[:16]


def summarize(
    fused: list[Document],
    selected: list[Document],
    *,
    dense: str,
    sparse: str,
    rerank: str = "skipped",
    search_ms: int = 0,
    rerank_ms: int = 0,
) -> RetrievalBatch:
    """Record rank changes and why rows disappeared. Cap wide summaries on disk."""
    statuses = [dense, sparse]
    status = "ok" if selected else "empty"
    if "unreadable" in statuses:
        status = "unreadable"
    elif dense not in {"ok", "disabled"} or sparse != "ok" or rerank == "unavailable":
        status = "degraded"
    rows: list[dict[str, Any]] = []
    keep = {chunk_key(doc): rank for rank, doc in enumerate(selected, 1)}
    for doc in fused[:128]:
        meta = doc.metadata
        key = chunk_key(doc)
        row: dict[str, Any] = {"id": short_key(key)}
        for name in ("dense_rank", "sparse_rank", "rrf_rank", "rerank_rank", "exact_hits"):
            if meta.get(name):
                row[name] = int(meta[name])
        if key in keep:
            row["selected_rank"] = keep[key]
        else:
            row["dropped"] = meta.get("drop_reason", "candidate_limit")
        rows.append(row)
    return RetrievalBatch(
        selected,
        {
            "status": status,
            "dense": dense,
            "sparse": sparse,
            "rerank": rerank,
            "search_ms": search_ms,
            "rerank_ms": rerank_ms,
            "candidates": len(fused),
            "selected": len(selected),
            "rows": rows,
            "truncated": len(rows) < len(fused),
        },
    )
