"""Rank lists without comparing BM25 or cosine scores across query variants."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable

from langchain_core.documents import Document

from app.core.config import settings


def chunk_key(doc: Document) -> str:
    return str(doc.metadata.get("chunk_id") or doc.id)


class BranchHits(list[Document]):
    def __init__(self, docs: Iterable[Document], *, partial: bool = False) -> None:
        super().__init__(docs)
        self.partial = partial


async def cover_missing(
    hits: BranchHits,
    targets: list[str] | None,
    search: Callable[[str], Awaitable[list[Document]]],
) -> BranchHits:
    """One restricted lookup per missed explicit source, never per KB file.

    Append behind pooled hits. Per-file rank one does not outrank the original
    cross-file search, and an empty lookup is not evidence about the document.
    """
    if targets and 1 < len(targets) <= 8:
        missing = set(targets) - {doc.metadata.get("document_id") for doc in hits}
        for target in dict.fromkeys(targets):
            if target not in missing:
                continue
            try:
                extra = await search(target)
            except Exception:
                hits.partial = True
                continue
            hits.extend(doc for doc in extra[:2] if doc.metadata.get("document_id") == target)
    return hits


def merge_queries(groups: list[list[Document]], *, partial: bool = False) -> BranchHits:
    """Keep stable tie order and the original raw score for debugging."""
    lookup: dict[str, Document] = {}
    votes: dict[str, float] = defaultdict(float)
    for group in groups:
        seen: set[str] = set()
        for rank, doc in enumerate(group, 1):
            key = chunk_key(doc)
            if key in seen:
                continue
            seen.add(key)
            votes[key] += 1 / (settings.retrieval_rrf_k + rank)
            existing = lookup.setdefault(key, doc)
            if existing is not doc:
                matches = existing.metadata.setdefault("query_matches", [])
                matches.extend(q for q in doc.metadata.get("query_matches", []) if q not in matches)
                existing.metadata["exact_hits"] = max(
                    existing.metadata.get("exact_hits", 0), doc.metadata.get("exact_hits", 0)
                )
    return BranchHits(
        (lookup[k] for k in sorted(lookup, key=votes.__getitem__, reverse=True)),
        partial=partial,
    )
