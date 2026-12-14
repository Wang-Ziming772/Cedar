"""Version- and generation-scoped hybrid retrieval for verification."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from time import perf_counter
from uuid import NAMESPACE_URL, uuid4, uuid5

from qdrant_client import AsyncQdrantClient, models
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models.source import EvidenceSpan, ParseBuild, SourceIndexGeneration, SourceVersion
from app.embeddings.factory import EmbeddingFactory
from app.embeddings.profile import embedding_profile, vector_collection
from app.ingestion.source_parser import PARSER_VERSION
from app.ingestion.structure import index_text
from app.retrieval.diagnostics import short_key
from app.retrieval.reranker import CANDIDATE_LIMIT, reranker
from app.retrieval.sparse import FTSIndex
from app.verification.sources import (
    SourceNotFoundError,
    digest,
    list_spans,
    prepare_document_version,
    resolve_version,
)

logger = logging.getLogger(__name__)
_COLLECTION_LOCK = asyncio.Lock()


@dataclass(frozen=True)
class EvidenceHit:
    span: EvidenceSpan
    score: float
    dense_score: float | None = None
    sparse_score: float | None = None


@dataclass(frozen=True)
class VersionRetrieval:
    hits: list[EvidenceHit]
    dense_status: str
    sparse_status: str
    generation_id: str | None
    elapsed_ms: int
    receipt: dict | None = None


def _collection() -> str:
    return vector_collection(verification=True)


@asynccontextmanager
async def _client():
    client = AsyncQdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key or None)
    try:
        yield client
    finally:
        await client.close()


def _sparse_key(generation_id: str) -> str:
    return f"verification-{generation_id}"


async def probe_active_generation(db: AsyncSession) -> str:
    """Check the most recently published active generation against both physical indexes."""
    sample = (
        await db.execute(
            select(SourceVersion, SourceIndexGeneration)
            .outerjoin(
                SourceIndexGeneration,
                SourceIndexGeneration.id == SourceVersion.active_generation_id,
            )
            .where(SourceVersion.active_generation_id.is_not(None))
            .order_by(SourceIndexGeneration.created_at.desc(), SourceVersion.id)
            .limit(1)
        )
    ).first()
    if sample is None:
        return "empty"
    version, generation = sample
    if (
        generation is None
        or generation.status != "ready"
        or generation.span_count < 1
        or generation.source_version_id != version.id
        or generation.parse_build_id != version.active_build_id
    ):
        return "invalid_pointer"
    if not _matches_profile(generation):
        return "rebuild_required"
    sparse = await asyncio.to_thread(
        FTSIndex().count, version.partition_id, _sparse_key(generation.id)
    )
    if sparse != generation.span_count:
        return "missing_sparse"
    if settings.embedding_provider == "none":
        return "ok"
    async with _client() as client:
        count = await client.count(
            collection_name=_collection(), count_filter=_scope(version, generation.id), exact=True
        )
    return "ok" if count.count == generation.span_count else "incomplete_dense"


def _matches_profile(generation: SourceIndexGeneration) -> bool:
    return (
        generation.embedding_model == settings.embedding_model
        and generation.embedding_profile == embedding_profile()
    )


def _must_match(key: str, value: str) -> models.FieldCondition:
    return models.FieldCondition(key=key, match=models.MatchValue(value=value))


def _scope(
    version: SourceVersion,
    generation_id: str,
    *,
    sections: tuple[str, ...] = (),
) -> models.Filter:
    conditions: list[models.Condition] = [
        _must_match("partition_id", version.partition_id),
        _must_match("source_version_id", version.id),
        _must_match("generation_id", generation_id),
    ]
    if sections:
        conditions.append(
            models.FieldCondition(key="section", match=models.MatchAny(any=list(sections)))
        )
    return models.Filter(must=conditions)


def _manifest(rows) -> str:
    return digest("\n".join(sorted(f"{span_id}:{sha256}" for span_id, sha256 in rows)))


def _point_id(generation_id: str, span_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"cedar:index:{generation_id}:{span_id}"))


def _payloads(
    partition_id: str, generation: SourceIndexGeneration, spans: list[EvidenceSpan],
) -> list[dict]:
    return [
        {
            "partition_id": partition_id,
            "source_version_id": generation.source_version_id,
            "generation_id": generation.id,
            "span_id": span.id,
            "sha256": span.sha256,
            "section": span.section,
            "table_caption": span.locator.get("table_caption"),
            "content": span.text,
        }
        for span in spans
    ]


async def _ensure_collection(client: AsyncQdrantClient) -> None:
    async with _COLLECTION_LOCK:
        if await client.collection_exists(_collection()):
            return
        await client.create_collection(
            collection_name=_collection(),
            vectors_config=models.VectorParams(
                size=settings.embedding_dimension,
                distance=models.Distance.COSINE,
            ),
        )


def _build_sparse(
    partition_id: str,
    generation: SourceIndexGeneration,
    payloads: list[dict],
) -> None:
    manager = FTSIndex()
    key = _sparse_key(generation.id)
    actual = _manifest((row["span_id"], digest(row["content"])) for row in payloads)
    if len(payloads) != generation.span_count or actual != generation.sha256:
        raise RuntimeError("Invalid sparse generation fingerprint.")
    manager.replace_scope(partition_id, key, payloads)
    if manager.count(partition_id, key) != generation.span_count:
        raise RuntimeError("Invalid sparse generation count.")


async def _build_dense(
    version: SourceVersion,
    generation: SourceIndexGeneration,
    payloads: list[dict],
) -> None:
    async with _client() as client:
        await _ensure_collection(client)
        model = EmbeddingFactory.get_instance()
        batch_size = min(settings.embedding_batch_size, settings.qdrant_upsert_batch_size)
        for start in range(0, len(payloads), batch_size):
            batch = payloads[start : start + batch_size]
            vectors = await asyncio.to_thread(model.embed_documents, [index_text(p) for p in batch])
            points = [
                models.PointStruct(
                    id=_point_id(generation.id, payload["span_id"]),
                    vector=vector,
                    payload={k: v for k, v in payload.items() if k != "content"},
                )
                for payload, vector in zip(batch, vectors, strict=True)
            ]
            await client.upsert(collection_name=_collection(), points=points, wait=True)
        scope = _scope(version, generation.id)
        expected = {
            _point_id(generation.id, entry["span_id"]): {
                key: value for key, value in entry.items() if key != "content"
            }
            for entry in payloads
        }
        offset = None
        while True:
            page, offset = await client.scroll(
                _collection(),
                scroll_filter=scope,
                limit=256,
                offset=offset,
                with_payload=True,
            )
            for point in page:
                if expected.pop(str(point.id), None) != point.payload:
                    raise RuntimeError("Invalid dense generation payload.")
            if offset is None:
                break
        if expected:
            raise RuntimeError("Invalid dense generation count.")


async def _remove_generation(
    version: SourceVersion, generation_id: str, profile: str | None,
) -> None:
    collection = (
        vector_collection(verification=True, profile=profile)
        if profile else f"{settings.qdrant_collection_prefix}_verification"
    )
    async with _client() as client:
        if await client.collection_exists(collection):
            await client.delete(collection, _scope(version, generation_id), wait=True)
    await asyncio.to_thread(
        FTSIndex().delete_index, version.partition_id, _sparse_key(generation_id)
    )


async def delete_partition_points(partition_id: str) -> None:
    async with _client() as client:
        legacy_name = f"{settings.qdrant_collection_prefix}_verification"
        for collection in (await client.get_collections()).collections:
            if collection.name == legacy_name or collection.name.startswith(f"{legacy_name}_e_"):
                await client.delete(
                    collection.name,
                    models.Filter(must=[_must_match("partition_id", partition_id)]),
                    wait=True,
                )


async def delete_document_generations(
    db: AsyncSession,
    partition_id: str,
    *,
    document_id: str | None = None,
    kb_id: str | None = None,
) -> None:
    """Remove all generations for a logically withdrawn document, KB or partition."""
    statement = (
        select(SourceVersion, SourceIndexGeneration.id, SourceIndexGeneration.embedding_profile)
        .join(SourceIndexGeneration, SourceIndexGeneration.source_version_id == SourceVersion.id)
        .where(SourceVersion.partition_id == partition_id)
    )
    if document_id is not None:
        statement = statement.where(SourceVersion.document_id == document_id)
    if kb_id is not None:
        statement = statement.where(SourceVersion.knowledge_base_id == kb_id)
    rows = (await db.execute(statement)).all()
    for version, generation_id, profile in rows:
        await _remove_generation(version, generation_id, profile)


async def build_generation(
    db: AsyncSession,
    partition_id: str,
    version_id: str,
    *,
    rebuild: bool = False,
    use_active_build: bool = False,
    publish: bool = True,
) -> str | None:
    """Build a shadow generation and publish only after both branches validate."""
    if use_active_build:
        version = await resolve_version(db, partition_id, version_id)
        build = (
            await db.get(ParseBuild, version.active_build_id)
            if version.active_build_id else None
        )
    else:
        version = await prepare_document_version(db, partition_id, version_id)
        build = await db.scalar(
            select(ParseBuild).where(
                ParseBuild.source_version_id == version.id,
                ParseBuild.parser_version == PARSER_VERSION,
            )
        )
    if build is None or not build.coverage["span_count"]:
        await db.commit()
        return version.active_generation_id
    if version.active_generation_id and build.id == version.active_build_id and not rebuild:
        current = await db.get(SourceIndexGeneration, version.active_generation_id)
        if current and current.status == "ready" and _matches_profile(current):
            return current.id
    spans = await list_spans(db, partition_id, version_id, build_id=build.id)
    previous_build_id = version.active_build_id
    previous_generation = version.active_generation_id
    generation_id = str(uuid4())
    generation = SourceIndexGeneration(
        id=generation_id,
        source_version_id=version.id,
        parse_build_id=build.id,
        status="building",
        span_count=len(spans),
        sha256=_manifest((span.id, span.sha256) for span in spans),
        embedding_model=settings.embedding_model,
        embedding_profile=embedding_profile(),
    )
    db.add(generation)
    await db.commit()
    payloads = _payloads(partition_id, generation, spans)
    try:
        await asyncio.to_thread(_build_sparse, partition_id, generation, payloads)
        if settings.embedding_provider != "none":
            await _build_dense(version, generation, payloads)
        await resolve_version(db, partition_id, version_id)
        if not publish:
            generation.status = "ready"
            await db.commit()
            return generation.id
        published = await db.scalar(
            update(SourceVersion)
            .where(
                SourceVersion.id == version_id,
                SourceVersion.active_build_id == previous_build_id,
                SourceVersion.active_generation_id == previous_generation,
            )
            .values(
                active_build_id=build.id,
                active_generation_id=generation.id,
                status=build.status,
                coverage=build.coverage,
            )
            .returning(SourceVersion.id)
        )
        if published is None:
            raise SourceNotFoundError()
        generation.status = "ready"
        await db.commit()
        return generation.id
    except Exception as exc:
        await db.rollback()
        # Cleanup before marking the generation and retain its row so deletion and
        # maintenance can retry cleanup if either service is unavailable.
        try:
            await db.refresh(version)
            await _remove_generation(version, generation_id, embedding_profile())
        except Exception:
            logger.warning("source_generation_cleanup_failed generation=%s", generation_id)
        await db.execute(
            update(SourceIndexGeneration)
            .where(SourceIndexGeneration.id == generation_id)
            .values(status="failed", error_code=type(exc).__name__[:50])
        )
        await db.commit()
        raise


async def _dense_search(
    version: SourceVersion,
    generation: SourceIndexGeneration,
    query: str,
    sections: tuple[str, ...],
    top_k: int,
) -> list[tuple[str, float]]:
    if not _matches_profile(generation):
        raise ValueError("The generation was built with a different embedding model.")
    vector = await asyncio.to_thread(EmbeddingFactory.get_instance().embed_query, query)
    async with _client() as client:
        result = await client.query_points(
            collection_name=_collection(),
            query=vector,
            query_filter=_scope(version, generation.id, sections=sections),
            limit=top_k,
            with_payload=True,
            with_vectors=False,
        )
    return [(point.payload["span_id"], point.score) for point in result.points if point.payload]


def _sparse_search(
    partition_id: str,
    generation: SourceIndexGeneration,
    query: str,
    sections: tuple[str, ...],
    top_k: int,
) -> list[tuple[str, float]]:
    store = FTSIndex()
    key = _sparse_key(generation.id)
    if store.count(partition_id, key) != generation.span_count:
        raise RuntimeError("Invalid sparse generation count.")
    return [
        (doc["span_id"], score)
        for doc, score in store.search(partition_id, [key], query, top_k=top_k, sections=sections)
    ]


async def retrieve_version(
    db: AsyncSession,
    partition_id: str,
    version_id: str,
    query: str,
    *,
    build_id: str | None = None,
    generation_id: str | None = None,
    sections: list[str] | tuple[str, ...] | None = None,
    top_k: int = 10,
) -> VersionRetrieval:
    """Return independently observed branch states using one authorized generation."""
    start = perf_counter()
    version = await resolve_version(db, partition_id, version_id)
    chosen_generation = generation_id or version.active_generation_id

    def elapsed() -> int:
        return round((perf_counter() - start) * 1000)

    if chosen_generation is None:
        return VersionRetrieval([], "unavailable", "unavailable", None, elapsed())
    generation = await db.get(SourceIndexGeneration, chosen_generation)
    if (
        generation is None
        or generation.source_version_id != version.id
        or (build_id is not None and generation.parse_build_id != build_id)
        or generation.status != "ready"
    ):
        if generation_id is not None:
            raise SourceNotFoundError()
        return VersionRetrieval([], "unavailable", "unavailable", None, elapsed())
    if not query.strip() or top_k <= 0:
        return VersionRetrieval([], "empty", "empty", generation.id, elapsed())
    allowed_sections = tuple(sections or ())
    top_k = min(top_k, settings.rerank_top_n)
    recall_size = max(top_k, settings.retrieval_top_k)

    async def sparse_branch() -> list[tuple[str, float]]:
        # Historical runs pin an immutable generation. Reconstruct only its
        # keyword index from the pinned spans. Broken legacy metadata must not
        # prevent either report type from reading the authorized original.
        if generation.embedding_profile is None:
            count = await asyncio.to_thread(
                FTSIndex().count, partition_id, _sparse_key(generation.id),
            )
            if count != generation.span_count:
                historical_spans = await list_spans(
                    db, partition_id, version_id, build_id=generation.parse_build_id,
                )
                await asyncio.to_thread(
                    _build_sparse,
                    partition_id,
                    generation,
                    _payloads(partition_id, generation, historical_spans),
                )
        return await asyncio.to_thread(
            _sparse_search, partition_id, generation, query, allowed_sections, recall_size,
        )

    dense_enabled = settings.embedding_provider != "none"
    dense, sparse = await asyncio.gather(
        _dense_search(version, generation, query, allowed_sections, recall_size)
        if dense_enabled else asyncio.sleep(0, result=[]),
        sparse_branch(),
        return_exceptions=True,
    )
    await resolve_version(db, partition_id, version_id)
    merged: dict[str, float] = {}
    branch_scores: list[dict[str, float]] = []
    statuses = []
    for result in (dense, sparse):
        if isinstance(result, (asyncio.CancelledError, SourceNotFoundError)):
            raise result
        if isinstance(result, Exception):
            if result is sparse and generation.embedding_profile is None:
                logger.warning(
                    "verification_legacy_sparse_unavailable error_type=%s",
                    type(result).__name__,
                )
            statuses.append("unavailable")
            branch_scores.append({})
            continue
        if isinstance(result, BaseException):
            raise result
        statuses.append("ok" if result else "empty")
        branch_scores.append(dict(result))
        for rank, (span_id, _) in enumerate(result, start=1):
            merged[span_id] = merged.get(span_id, 0.0) + 1.0 / (settings.retrieval_rrf_k + rank)

    if not dense_enabled:
        statuses[0] = "disabled"

    def receipt(hits, order, search_ms, rerank_ms):
        rerank = getattr(order, "status", "skipped")
        dense_state = statuses[0]
        if dense_enabled and not _matches_profile(generation):
            dense_state = "incompatible"
        failed = any(
            status in {"unavailable", "incompatible"}
            for status in (dense_state, statuses[1], rerank)
        )
        ranks = [
            {span_id: n for n, span_id in enumerate(branch, 1)}
            for branch in branch_scores
        ]
        positions = {index: n for n, index in enumerate(order, 1)}
        rows = []
        for index, hit in enumerate(hits):
            key = hit.span.id
            rank = positions[index]
            row = {
                "id": short_key(key), "ordinal": hit.span.ordinal,
                "rrf_rank": index + 1, "page": hit.span.locator.get("page"),
                "dense_rank": ranks[0].get(key), "sparse_rank": ranks[1].get(key),
            }
            if rerank == "ok":
                row["rerank_rank"] = rank
            if rank <= top_k:
                row["selected_rank"] = rank
            else:
                row["dropped"] = "rank_limit"
            rows.append(row)
        return {
            "status": "degraded" if failed else "ok" if hits else "empty",
            "dense": dense_state, "sparse": statuses[1], "rerank": rerank,
            "search_ms": search_ms, "rerank_ms": rerank_ms, "candidates": len(merged),
            "selected": min(len(order), top_k), "rows": rows, "truncated": len(merged) > len(rows),
        }

    if not merged:
        return VersionRetrieval(
            [], statuses[0], statuses[1], generation.id, elapsed(), receipt([], [], elapsed(), 0)
        )
    statement = select(EvidenceSpan).where(
        EvidenceSpan.source_version_id == version.id,
        EvidenceSpan.parse_build_id == generation.parse_build_id,
        EvidenceSpan.id.in_(merged),
    )
    if allowed_sections:
        statement = statement.where(EvidenceSpan.section.in_(allowed_sections))
    spans = {span.id: span for span in await db.scalars(statement)}
    hits = [
        EvidenceHit(
            spans[span_id],
            score,
            branch_scores[0].get(span_id),
            branch_scores[1].get(span_id),
        )
        for span_id, score in sorted(merged.items(), key=lambda hit: (-hit[1], hit[0]))
        if span_id in spans
    ][:CANDIDATE_LIMIT]
    search_ms = elapsed()
    order = await reranker.order(
        query, ["\n".join(filter(None, (hit.span.section, hit.span.text))) for hit in hits],
    )
    return VersionRetrieval(
        [hits[index] for index in order[:top_k]], statuses[0], statuses[1],
        generation.id, elapsed(), receipt(hits, order, search_ms, elapsed() - search_ms),
    )
