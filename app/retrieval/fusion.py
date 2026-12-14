"""Reciprocal Rank Fusion + HybridRetriever — combines dense and sparse results."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from time import perf_counter
from typing import cast

from langchain_core.documents import Document
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.db.models.document import Document as StoredDocument
from app.db.models.knowledge_base import KnowledgeBase
from app.db.models.partition import Partition
from app.db.session import async_session
from app.retrieval.dense import DenseRetriever
from app.retrieval.diagnostics import RetrievalUnavailableError, summarize
from app.retrieval.ranking import chunk_key
from app.retrieval.reranker import CANDIDATE_LIMIT, reranker
from app.retrieval.sparse import FTSIndex, SparseRetriever


class RRF:
    """Reciprocal Rank Fusion — combines ranked lists from multiple retrievers."""

    @staticmethod
    def fuse(
        dense_results: list[Document],
        sparse_results: list[Document],
        k: int | None = None,
    ) -> list[Document]:
        """Fuse two ranked result lists using Reciprocal Rank Fusion.

        Formula: score(chunk) = sum( 1 / (k + rank_i) ) for each retriever i
        where rank_i is 1-indexed.

        Results are deduplicated by chunk_id and sorted by RRF score descending.

        Args:
            dense_results: Ranked list from DenseRetriever (best first).
            sparse_results: Ranked list from SparseRetriever (best first).
            k: RRF constant (default 60, per TREC best practice).

        Returns:
            Fused and deduplicated Document list sorted by RRF score desc.
        """
        fusion_k = k if k is not None else settings.retrieval_rrf_k

        # Collect RRF scores per chunk_id
        scores: dict[str, float] = defaultdict(float)
        docs_by_id: dict[str, Document] = {}

        def _add_results(results: list[Document], channel: str) -> None:
            for rank, doc in enumerate(results, start=1):
                chunk_id = str(doc.metadata.get("chunk_id", doc.id))
                rrf_score = 1.0 / (fusion_k + rank)
                scores[chunk_id] += rrf_score
                if chunk_id not in docs_by_id:
                    docs_by_id[chunk_id] = doc.model_copy(update={"metadata": dict(doc.metadata)})
                else:
                    existing = docs_by_id[chunk_id]
                    matches = list(existing.metadata.get("query_matches", []))
                    matches.extend(doc.metadata.get("query_matches", []))
                    existing.metadata["query_matches"] = list(dict.fromkeys(matches))
                meta = docs_by_id[chunk_id].metadata
                meta[f"{channel}_rank"] = rank
                if doc.metadata.get("exact_hits"):
                    meta["exact_hits"] = doc.metadata["exact_hits"]

        _add_results(dense_results, "dense")
        _add_results(sparse_results, "sparse")

        # Sort by RRF score desc
        sorted_ids = sorted(scores.keys(), key=lambda cid: scores[cid], reverse=True)

        fused: list[Document] = []
        for chunk_id in sorted_ids:
            doc = docs_by_id[chunk_id]
            doc.metadata["rrf_score"] = scores[chunk_id]
            doc.metadata["rrf_rank"] = len(fused) + 1
            fused.append(doc)

        return fused


def admit_candidates(
    fused: list[Document], requested: list[str], queries: list[str], candidate_limit: int,
) -> list[Document]:
    """Select one bounded pool in RRF order before any neural scoring."""
    # Keep one representative for every sub-query before filling the remaining
    # total candidate budget by fused rank. This bounds multi-query expansion
    # without dropping low-ranked but unique topic coverage.
    representative_ids: set[str] = set()
    for target in requested:
        first = next((d for d in fused if d.metadata.get("document_id") == target), None)
        if first:
            representative_ids.add(chunk_key(first))
    for query in queries:
        if len(representative_ids) >= candidate_limit:
            break
        for doc in fused:
            if query in doc.metadata.get("query_matches", []):
                representative_ids.add(chunk_key(doc))
                break

    selected_ids = set(representative_ids)
    # Prefer literal symbol/version matches for candidate admission only.
    # The neural ranker still sees the original, natural-language question.
    for doc in sorted(fused, key=lambda d: -d.metadata.get("exact_hits", 0)):
        if len(selected_ids) >= candidate_limit:
            break
        selected_ids.add(chunk_key(doc))

    return [
        doc
        for doc in fused
        if chunk_key(doc) in selected_ids
    ][:candidate_limit]


def unique_ordered(
    candidates: list[Document], order: list[int], *, scored: bool,
) -> list[Document]:
    """Annotate ranks and collapse repeats within the same file only."""
    ranked: list[Document] = []
    seen: set[str] = set()
    for rank, index in enumerate(order, 1):
        doc = candidates[index]
        document_id = str(doc.metadata.get("document_id") or "")
        if scored:
            doc.metadata["rerank_rank"] = rank
        # Keep identical text from different versions available for comparison.
        fingerprint = doc.metadata.get("content_sha256") or doc.page_content
        key = f"{document_id or chunk_key(doc)}:{fingerprint}"
        if key in seen:
            doc.metadata["drop_reason"] = "duplicate"
            continue
        seen.add(key)
        doc.metadata["drop_reason"] = "rank_limit"
        ranked.append(doc)
    return ranked


def select_coverage(
    ranked: list[Document], targets: list[str], limit: int
) -> list[Document]:
    """Reserve a best hit per explicit source, then retain relevance order."""
    wanted = set(targets)
    keep: set[str] = set()
    for doc in ranked:
        source = str(doc.metadata.get("document_id") or "")
        if source in wanted and len(keep) < limit:
            keep.add(chunk_key(doc))
            wanted.remove(source)
    for doc in ranked:
        if len(keep) >= limit:
            break
        keep.add(chunk_key(doc))
    return [doc for doc in ranked if chunk_key(doc) in keep]


class HybridRetriever:
    """Combines DenseRetriever + SparseRetriever, runs in parallel, fuses with RRF.

    This is the primary retrieval entry point for the RAG pipeline.
    """

    def __init__(
        self,
        *,
        dense_retriever: DenseRetriever | None = None,
        sparse_retriever: SparseRetriever | None = None,
        fts_index: FTSIndex | None = None,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> None:
        self._dense = dense_retriever or DenseRetriever()
        self._sparse = sparse_retriever or SparseRetriever(fts_index)
        self._sessions = session_factory
        if dense_retriever is None and sparse_retriever is None:
            self._sessions = session_factory or async_session

    async def _readable_document_ids(
        self, partition_id: str, kb_ids: list[str], document_ids: list[str] | None,
    ) -> list[str] | None:
        if self._sessions is None:
            return document_ids
        query = (
            select(StoredDocument.id)
            .join(KnowledgeBase, KnowledgeBase.id == StoredDocument.knowledge_base_id)
            .join(Partition, Partition.id == StoredDocument.partition_id)
            .where(
                StoredDocument.partition_id == partition_id,
                StoredDocument.knowledge_base_id.in_(kb_ids),
                KnowledgeBase.partition_id == partition_id,
                Partition.status == "active",
                StoredDocument.status == "ready",
                or_(
                    StoredDocument.error_code.is_(None),
                    StoredDocument.error_code != "DELETE_CLEANUP_FAILED",
                ),
            )
        )
        if document_ids is not None:
            query = query.where(StoredDocument.id.in_(document_ids))
        async with self._sessions() as db:
            return list(await db.scalars(query))

    async def _live_results(
        self, documents: list[Document], partition_id: str, kb_ids: list[str],
    ) -> list[Document]:
        if self._sessions is None:
            return documents
        document_ids = list({str(doc.metadata.get("document_id") or "") for doc in documents})
        allowed = set(await self._readable_document_ids(partition_id, kb_ids, document_ids) or [])
        return [doc for doc in documents if doc.metadata.get("document_id") in allowed]

    async def retrieve(
        self,
        queries: list[str],
        partition_id: str,
        knowledge_base_ids: list[str],
        *,
        document_ids: list[str] | None = None,
        dense_top_k: int | None = None,
        sparse_top_k: int | None = None,
        rrf_k: int | None = None,
        ranking_query: str | None = None,
    ) -> list[Document]:
        """Run dense and sparse retrieval in parallel, then fuse with RRF.

        Args:
            queries: Query string(s) to search.
            partition_id: Partition filter.
            knowledge_base_ids: KB IDs to search.
            document_ids: Optional exact document IDs to constrain both retrievers.
            dense_top_k: Override for dense retrieval top_k.
            sparse_top_k: Override for sparse retrieval top_k.
            rrf_k: RRF constant.

        Returns:
            Fused, deduplicated, RRF-scored Document list.
        """
        started = perf_counter()
        requested = list(dict.fromkeys(document_ids or []))
        d_top = dense_top_k or settings.retrieval_top_k
        s_top = sparse_top_k or settings.retrieval_top_k
        document_ids = await self._readable_document_ids(
            partition_id, knowledge_base_ids, document_ids,
        )
        if document_ids == [] or (requested and set(requested) != set(document_ids or [])):
            return summarize([], [], dense="unreadable", sparse="unreadable")

        # Run dense + sparse in parallel
        dense_enabled = settings.embedding_provider != "none"
        dense_kb_ids = knowledge_base_ids if dense_enabled else []
        if dense_enabled and self._sessions is not None:
            async with self._sessions() as db:
                dense_kb_ids = list(await db.scalars(select(KnowledgeBase.id).where(
                    KnowledgeBase.partition_id == partition_id,
                    KnowledgeBase.id.in_(knowledge_base_ids),
                    KnowledgeBase.embedding_model == settings.embedding_model,
                    KnowledgeBase.embedding_dimension == settings.embedding_dimension,
                )))
        # Never fan out when the list was populated from an entire knowledge base.
        coverage = {"cover_documents": True} if 1 < len(requested) <= 8 else {}
        dense_task = self._dense.retrieve(
            queries=queries,
            partition_id=partition_id,
            knowledge_base_ids=dense_kb_ids,
            document_ids=document_ids,
            top_k=d_top,
            **coverage,
        ) if dense_kb_ids else asyncio.sleep(0, result=[])
        sparse_task = self._sparse.retrieve(
            queries=queries,
            partition_id=partition_id,
            knowledge_base_ids=knowledge_base_ids,
            document_ids=document_ids,
            top_k=s_top,
            **coverage,
        )

        raw_outcomes = await asyncio.gather(
            dense_task, sparse_task, return_exceptions=True
        )
        outcomes = cast(
            list[list[Document] | BaseException],
            raw_outcomes,
        )
        dense_outcome, sparse_outcome = outcomes
        for outcome in outcomes:
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
        dense_state = "ok"
        if not dense_kb_ids:
            dense_state = "incompatible" if dense_enabled else "disabled"
        elif isinstance(dense_outcome, BaseException):
            dense_state = "unavailable"
        elif getattr(dense_outcome, "partial", False) or (
            len(dense_kb_ids) < len(knowledge_base_ids)
        ):
            dense_state = "partial"
        sparse_state = "unavailable" if isinstance(sparse_outcome, BaseException) else "ok"
        if getattr(sparse_outcome, "partial", False):
            sparse_state = "partial"
        if (
            dense_state in {"unavailable", "incompatible", "disabled"}
            and sparse_state == "unavailable"
        ):
            raise RetrievalUnavailableError(details={"dense": dense_state, "sparse": sparse_state})

        # If one side fails, use the other
        dense_results: list[Document] = (
            [] if isinstance(dense_outcome, BaseException) else dense_outcome
        )
        sparse_results: list[Document] = (
            [] if isinstance(sparse_outcome, BaseException) else sparse_outcome
        )

        if requested:
            scoped = set(requested)
            dense_results = [d for d in dense_results if d.metadata.get("document_id") in scoped]
            sparse_results = [d for d in sparse_results if d.metadata.get("document_id") in scoped]
        # Fuse
        fused = RRF.fuse(
            dense_results=dense_results,
            sparse_results=sparse_results,
            k=rrf_k,
        )
        fused = await self._live_results(fused, partition_id, knowledge_base_ids)
        document_wide = d_top >= settings.document_wide_retrieval_top_k
        # A small custom top-k may be smaller than the explicit source count.
        pool_limit = max(d_top + s_top, min(len(requested), 8))
        candidate_limit = pool_limit if document_wide else min(pool_limit, CANDIDATE_LIMIT)

        candidates = admit_candidates(fused, requested, queries, candidate_limit)
        search_ms = round((perf_counter() - started) * 1000)
        if document_wide:
            return summarize(fused, candidates, dense=dense_state, sparse=sparse_state,
                             search_ms=search_ms)
        rerank_start = perf_counter()
        order = await reranker.order(
            ranking_query or "\n".join(queries),
            [
                "\n".join(filter(None, (doc.metadata.get("section"), doc.page_content)))
                for doc in candidates
            ],
        )
        rerank_state = getattr(order, "status", "ok")
        ranked = unique_ordered(candidates, order, scored=rerank_state == "ok")
        selected = select_coverage(ranked, requested, settings.rerank_top_n)
        return summarize(
            fused, selected, dense=dense_state, sparse=sparse_state, search_ms=search_ms,
            rerank=rerank_state, rerank_ms=round((perf_counter() - rerank_start) * 1000),
        )

    async def retrieve_exact_chunks(
        self,
        *,
        chunk_ids: list[str],
        partition_id: str,
        knowledge_base_ids: list[str],
        document_ids: list[str] | None = None,
    ) -> list[Document]:
        """Validate snapshot IDs against the current authoritative vector index."""
        document_ids = await self._readable_document_ids(
            partition_id, knowledge_base_ids, document_ids,
        )
        if document_ids == []:
            return []
        try:
            dense_result = await self._dense.retrieve_exact_chunks(
                chunk_ids=chunk_ids,
                partition_id=partition_id,
                knowledge_base_ids=knowledge_base_ids,
                document_ids=document_ids,
            )
        except Exception:
            # Snapshot reuse is optional. Do not let a possibly lagging local
            # BM25 cache certify text that Qdrant cannot currently confirm.
            return []
        return await self._live_results(dense_result, partition_id, knowledge_base_ids)

    async def retrieve_structure_chunks(
        self,
        *,
        anchors: list[dict[str, object]],
        partition_id: str,
        knowledge_base_ids: list[str],
        document_ids: list[str] | None = None,
    ) -> list[Document]:
        """Read current local neighbors around already selected document evidence."""
        document_ids = await self._readable_document_ids(
            partition_id, knowledge_base_ids, document_ids,
        )
        if document_ids == []:
            return []
        try:
            dense_result = await self._dense.retrieve_adjacent_chunks(
                anchors=anchors,
                partition_id=partition_id,
                knowledge_base_ids=knowledge_base_ids,
                document_ids=document_ids,
            )
        except Exception:
            # Context expansion is a conservative enhancement. The main
            # evidence path remains valid if the optional read cannot finish.
            return []
        return await self._live_results(dense_result, partition_id, knowledge_base_ids)
