"""Build verification generations in an isolated FTS5 file and in-memory Qdrant."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from time import perf_counter
from unittest.mock import patch

from app.core.config import settings
from app.db.models import SourceIndexGeneration
from app.db.session import async_session
from app.retrieval import verification
from evals.papers.retrieval import benchmark_dir, require_services


@asynccontextmanager
async def indexed_versions(partition: str, versions: list[str]):
    from qdrant_client import AsyncQdrantClient

    folder = benchmark_dir()
    require_services()
    client = AsyncQdrantClient(location=":memory:")

    @asynccontextmanager
    async def session():
        yield client

    report = {
        "embedding": settings.embedding_model,
        "reranker": settings.reranker_model,
        "embedding_batch": settings.embedding_batch_size,
        "rerank_batch": settings.reranker_batch_size,
        "documents": {},
    }
    try:
        with patch.object(verification, "_client", session):
            for key in dict.fromkeys(versions):
                start = perf_counter()
                async with async_session() as db:
                    gid = await verification.build_generation(db, partition, key)
                    generation = await db.get(SourceIndexGeneration, gid) if gid else None
                    if (
                        not generation
                        or generation.status != "ready"
                        or generation.source_version_id != key
                        or generation.embedding_model != settings.embedding_model
                    ):
                        raise RuntimeError("Invalid version index")
                    report["documents"][key] = {
                        "span_count": generation.span_count,
                        "seconds": round(perf_counter() - start, 3),
                    }
                print(key, "indexed", flush=True)
            yield
    finally:
        await client.close()
        (folder / "version-index.json").write_text(json.dumps(report, indent=2), encoding="utf8")
