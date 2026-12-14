#!/usr/bin/env python3
"""Rebuild chat and verification indexes without deleting the previous vector space."""

from __future__ import annotations

import argparse
import asyncio
import sys

from qdrant_client import AsyncQdrantClient, models
from sqlalchemy import select, update

sys.path.insert(0, ".")

from app.core.config import settings
from app.db.models.document import Document
from app.db.models.knowledge_base import KnowledgeBase
from app.db.models.partition import Partition
from app.db.models.source import SourceIndexGeneration, SourceVersion
from app.db.session import async_session
from app.embeddings.profile import embedding_profile, vector_collection
from app.ingestion.indexer import Indexer
from app.ingestion.service import IngestionService
from app.retrieval.sparse import FTSIndex
from app.retrieval.verification import _scope, _sparse_key, build_generation


def _document_scope(doc: Document) -> models.Filter:
    return models.Filter(
        must=[
            models.FieldCondition(key=key, match=models.MatchValue(value=value))
            for key, value in {
                "partition_id": doc.partition_id,
                "knowledge_base_id": doc.knowledge_base_id,
                "document_id": doc.id,
            }.items()
        ]
    )


async def _chat_complete(client: AsyncQdrantClient, doc: Document) -> bool:
    count = await asyncio.to_thread(
        FTSIndex().count,
        doc.partition_id,
        doc.knowledge_base_id,
        doc.id,
    )
    if not count or count != doc.chunk_count:
        return False
    if settings.embedding_provider == "none":
        return True
    if not await client.collection_exists(vector_collection()):
        return False
    dense = await client.count(vector_collection(), count_filter=_document_scope(doc), exact=True)
    return dense.count == count


async def _legacy_chunks(client: AsyncQdrantClient, doc: Document) -> list[dict]:
    collection = settings.qdrant_collection_prefix
    if not await client.collection_exists(collection):
        return []
    chunks = []
    offset = None
    while True:
        points, offset = await client.scroll(
            collection,
            scroll_filter=_document_scope(doc),
            limit=128,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        for point in points:
            payload = point.payload or {}
            if isinstance(payload.get("content"), str) and isinstance(
                payload.get("chunk_index"), int
            ):
                chunks.append(payload)
        if offset is None:
            break
    unique = {chunk["chunk_index"]: chunk for chunk in chunks}
    if doc.chunk_count and len(chunks) == len(unique) == doc.chunk_count:
        return [unique[key] for key in sorted(unique)]
    return []


async def _rebuild_chat(client: AsyncQdrantClient, doc: Document) -> None:
    if await _chat_complete(client, doc):
        return
    chunks = await _legacy_chunks(client, doc)
    if chunks:
        await Indexer(qdrant_client=client).index_document(doc, chunks)
    else:
        await IngestionService.reindex_document(doc.id)
        async with async_session() as db:
            doc = await db.get_one(Document, doc.id)
    if not await _chat_complete(client, doc):
        raise RuntimeError(f"Document {doc.id} did not produce complete dense and FTS5 indexes.")


async def _documents(partition_id: str | None, kb_id: str | None) -> list[Document]:
    query = (
        select(Document)
        .join(Partition, Partition.id == Document.partition_id)
        .where(
            Partition.status == "active",
            Document.status == "ready",
            (Document.error_code.is_(None) | (Document.error_code != "DELETE_CLEANUP_FAILED")),
        )
        .order_by(Document.created_at, Document.id)
    )
    if partition_id is not None:
        query = query.where(Document.partition_id == partition_id)
    if kb_id is not None:
        query = query.where(Document.knowledge_base_id == kb_id)
    async with async_session() as db:
        return list(await db.scalars(query))


async def _versions(partition_id: str | None, kb_id: str | None) -> list[SourceVersion]:
    query = (
        select(SourceVersion)
        .join(Partition, Partition.id == SourceVersion.partition_id)
        .where(Partition.status == "active", SourceVersion.active_generation_id.is_not(None))
        .order_by(SourceVersion.partition_id, SourceVersion.id)
    )
    if partition_id is not None:
        query = query.where(SourceVersion.partition_id == partition_id)
    if kb_id is not None:
        query = query.where(SourceVersion.knowledge_base_id == kb_id)
    async with async_session() as db:
        return list(await db.scalars(query))


async def _matching_generation(
    client: AsyncQdrantClient,
    version: SourceVersion,
) -> SourceIndexGeneration | None:
    async with async_session() as db:
        generations = list(
            await db.scalars(
                select(SourceIndexGeneration)
                .where(
                    SourceIndexGeneration.source_version_id == version.id,
                    SourceIndexGeneration.parse_build_id == version.active_build_id,
                    SourceIndexGeneration.embedding_model == settings.embedding_model,
                    SourceIndexGeneration.embedding_profile == embedding_profile(),
                    SourceIndexGeneration.status == "ready",
                )
                .order_by(SourceIndexGeneration.created_at.desc())
            )
        )
    collection = vector_collection(verification=True)
    dense_enabled = settings.embedding_provider != "none"
    if not generations or (dense_enabled and not await client.collection_exists(collection)):
        return None
    for generation in generations:
        sparse = await asyncio.to_thread(
            FTSIndex().count,
            version.partition_id,
            _sparse_key(generation.id),
        )
        if sparse != generation.span_count:
            continue
        if not dense_enabled:
            return generation
        dense = await client.count(
            collection,
            count_filter=_scope(version, generation.id),
            exact=True,
        )
        if dense.count == sparse:
            return generation
    return None


async def _activate(
    client: AsyncQdrantClient,
    partition_id: str | None,
    kb_id: str | None,
) -> None:
    for doc in await _documents(partition_id, kb_id):
        if not await _chat_complete(client, doc):
            raise RuntimeError(f"Cannot activate search: document {doc.id} is not fully indexed.")
    generations = []
    for version in await _versions(partition_id, kb_id):
        generation = await _matching_generation(client, version)
        if generation is None:
            raise RuntimeError(
                f"Cannot activate search: verification source {version.id} is incomplete."
            )
        generations.append((version, generation.id))

    async with async_session() as db:
        for version, generation_id in generations:
            published = await db.scalar(
                update(SourceVersion)
                .where(
                    SourceVersion.id == version.id,
                    SourceVersion.active_build_id == version.active_build_id,
                    SourceVersion.active_generation_id == version.active_generation_id,
                )
                .values(active_generation_id=generation_id)
                .returning(SourceVersion.id)
            )
            if published is None:
                raise RuntimeError(
                    "A verification source changed during reindex. Retry activation."
                )
        kb_query = update(KnowledgeBase).where(
            KnowledgeBase.partition_id.in_(
                select(Partition.id).where(Partition.status == "active")
            ),
        )
        if partition_id is not None:
            kb_query = kb_query.where(KnowledgeBase.partition_id == partition_id)
        if kb_id is not None:
            kb_query = kb_query.where(KnowledgeBase.id == kb_id)
        await db.execute(
            kb_query.values(
                embedding_model=settings.embedding_model,
                embedding_dimension=settings.embedding_dimension,
            )
        )
        await db.commit()


async def _run(args: argparse.Namespace) -> None:
    marker = settings.data_path / f"activate-search-{embedding_profile()}.ready"
    if args.activate_staged and not marker.is_file():
        return
    client = AsyncQdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key or None)
    try:
        if args.activate_staged:
            await _activate(client, None, None)
            marker.unlink()
            return
        if args.document_id:
            docs = [
                doc
                for doc in await _documents(args.partition_id, None)
                if doc.id == args.document_id
            ]
            if not docs:
                raise ValueError("指定文档不存在或尚未就绪。")
            await _rebuild_chat(client, docs[0])
            return
        if args.kb_id:
            async with async_session() as db:
                kb = await db.get(KnowledgeBase, args.kb_id)
                if not kb or kb.partition_id != args.partition_id:
                    raise ValueError("指定知识库不属于该分区。")

        docs = await _documents(args.partition_id, args.kb_id)
        versions = await _versions(args.partition_id, args.kb_id)
        for index, doc in enumerate(docs, start=1):
            await _rebuild_chat(client, doc)
            print(f"查阅索引 {index}/{len(docs)}", flush=True)
        for index, version in enumerate(versions, start=1):
            if not await _matching_generation(client, version):
                async with async_session() as db:
                    await build_generation(
                        db,
                        version.partition_id,
                        version.id,
                        use_active_build=True,
                        publish=False,
                    )
            print(f"核验索引 {index}/{len(versions)}", flush=True)

        if args.stage_only:
            pending = marker.with_suffix(".tmp")
            pending.write_text("ready\n", encoding="utf-8")
            pending.replace(marker)
        else:
            await _activate(client, args.partition_id, args.kb_id)
            print("新索引已启用。", flush=True)
    finally:
        await client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="重建 Qdrant 和 FTS5 索引")
    parser.add_argument("--partition-id")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--all", action="store_true")
    group.add_argument("--kb-id")
    group.add_argument("--document-id")
    group.add_argument("--activate-staged", action="store_true")
    parser.add_argument("--stage-only", action="store_true")
    args = parser.parse_args()
    if args.stage_only and not args.all:
        parser.error("--stage-only requires --all")
    if bool(args.kb_id or args.document_id) != bool(args.partition_id):
        parser.error("--partition-id is required with --kb-id or --document-id")
    try:
        asyncio.run(_run(args))
    except Exception as exc:
        print(f"重建失败：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
