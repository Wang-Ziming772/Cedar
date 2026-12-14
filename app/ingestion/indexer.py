"""Write deterministic Qdrant points and transactional FTS5 entries."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from itertools import batched
from typing import Any

from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from app.core.config import settings
from app.core.errors import VectorStoreUnavailableError
from app.embeddings.factory import EmbeddingFactory
from app.embeddings.profile import vector_collection
from app.ingestion.structure import index_text
from app.retrieval.sparse import FTSIndex


def _make_chunk_point_id(
    partition_id: str,
    document_id: str,
    chunk_index: int,
    content_sha256: str,
) -> str:
    """Generate a deterministic UUIDv5 for a chunk point.

    Namespace: DNS-style "agentic-rag.local"
    Name: partition_id + document_id + chunk_index + content_sha256
    """
    namespace = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")  # DNS namespace
    name = f"{partition_id}:{document_id}:{chunk_index}:{content_sha256}"
    return str(uuid.uuid5(namespace, name))


def _sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


class Indexer:
    """Coordinates chunk embedding and upsert into Qdrant and FTS5."""

    def __init__(
        self,
        *,
        embeddings: EmbeddingFactory | None = None,
        qdrant_client: AsyncQdrantClient | None = None,
        fts_index: FTSIndex | None = None,
    ) -> None:
        self._embeddings = embeddings or EmbeddingFactory.get_instance()
        self._fts = fts_index or FTSIndex()
        self._collection_name = vector_collection()
        self._qdrant: AsyncQdrantClient | None = qdrant_client
        self._owns_qdrant_client = qdrant_client is None

    async def close(self) -> None:
        """Close a lazily-created Qdrant client owned by this indexer."""
        if self._owns_qdrant_client and self._qdrant is not None:
            await self._qdrant.close()
            self._qdrant = None

    async def _get_client(self) -> AsyncQdrantClient:
        if self._qdrant is None:
            self._qdrant = AsyncQdrantClient(
                url=settings.qdrant_url,
                api_key=settings.qdrant_api_key or None,
            )
        return self._qdrant

    async def _ensure_collection(self) -> None:
        """Create the collection if it doesn't exist."""
        client = await self._get_client()
        try:
            await client.get_collection(self._collection_name)
        except Exception:
            await client.create_collection(
                collection_name=self._collection_name,
                vectors_config=models.VectorParams(
                    size=settings.embedding_dimension,
                    distance=models.Distance.COSINE,
                ),
            )

    async def index_document(
        self,
        document: Any,  # Document ORM instance
        chunks: list[dict[str, Any]],
    ) -> int:
        """Index all chunks for a document.

        Args:
            document: Document ORM object (must have id, partition_id, knowledge_base_id,
                      original_name).
            chunks: List of chunk dicts. Each must have:
                    - content (str)
                    - chunk_index (int)
                    - page (int | None)
                    - section (str | None)
                    - token_count (int)

        Returns:
            Number of chunks indexed.
        """
        if not chunks:
            return 0

        dense_enabled = settings.embedding_provider != "none"
        if dense_enabled:
            await self._ensure_collection()

        partition_id = document.partition_id
        document_id = document.id
        kb_id = document.knowledge_base_id
        source_name = document.original_name

        sparse_docs: list[dict[str, Any]] = []
        points: list[models.PointStruct] = []
        upsert_batch_size = settings.qdrant_upsert_batch_size
        client = await self._get_client() if dense_enabled else None
        try:
            for chunk_batch in batched(chunks, settings.embedding_batch_size):
                vectors = None
                if client is not None:
                    vectors = await asyncio.to_thread(
                        self._embeddings.embed_documents,
                        [index_text(chunk) for chunk in chunk_batch],
                    )
                    if len(vectors) != len(chunk_batch):
                        raise ValueError("Unexpected embedding count")
                for index, chunk in enumerate(chunk_batch):
                    content = chunk["content"]
                    content_sha = _sha256(content)
                    point_id = _make_chunk_point_id(
                        partition_id=partition_id,
                        document_id=document_id,
                        chunk_index=chunk["chunk_index"],
                        content_sha256=content_sha,
                    )
                    payload = {
                        "partition_id": partition_id,
                        "knowledge_base_id": kb_id,
                        "document_id": document_id,
                        "chunk_id": point_id,
                        "chunk_index": chunk["chunk_index"],
                        "source_name": source_name,
                        "page": chunk.get("page"),
                        "section": chunk.get("section"),
                        "content": content,
                        "content_sha256": content_sha,
                        "token_count": chunk.get("token_count", len(content.split())),
                    }
                    sparse_docs.append(payload)
                    if vectors is None or client is None:
                        continue
                    points.append(
                        models.PointStruct(id=point_id, vector=vectors[index], payload=payload)
                    )
                    if len(points) == upsert_batch_size:
                        await client.upsert(
                            collection_name=self._collection_name, points=points, wait=True
                        )
                        points = []
            if points and client is not None:
                await client.upsert(
                    collection_name=self._collection_name, points=points, wait=True
                )
        except UnexpectedResponse as e:
            raise VectorStoreUnavailableError(
                f"Qdrant upsert failed: {e}"
            ) from e

        # Update only this document's sparse entries. The previous implementation
        # scrolled and rebuilt the entire KB after every upload.
        await asyncio.to_thread(
            self._fts.upsert_document,
            partition_id,
            kb_id,
            document_id,
            sparse_docs,
        )

        return len(chunks)

    async def _delete_points(self, partition_id: str, **filters: str) -> int:
        client = await self._get_client()
        scope = models.Filter(must=[
            models.FieldCondition(key=key, match=models.MatchValue(value=value))
            for key, value in {"partition_id": partition_id, **filters}.items()
        ])
        prefix = settings.qdrant_collection_prefix
        collections = await client.get_collections()
        deleted = 0
        for collection in collections.collections:
            name = collection.name
            if name != prefix and not name.startswith(f"{prefix}_e_"):
                continue
            result = await client.delete(name, scope, wait=True)
            deleted += int(result.status == models.UpdateStatus.COMPLETED)
        return deleted

    async def delete_document_points(
        self, partition_id: str, document_id: str, knowledge_base_id: str | None = None,
    ) -> int:
        deleted = await self._delete_points(partition_id, document_id=document_id)
        if knowledge_base_id:
            await asyncio.to_thread(
                self._fts.delete_document, partition_id, knowledge_base_id, document_id,
            )
        return deleted

    async def delete_knowledge_base_points(self, partition_id: str, kb_id: str) -> int:
        deleted = await self._delete_points(partition_id, knowledge_base_id=kb_id)
        await asyncio.to_thread(self._fts.delete_index, partition_id, kb_id)
        return deleted

    async def delete_partition_points(self, partition_id: str) -> None:
        await self._delete_points(partition_id)
        await asyncio.to_thread(self._fts.delete_partition, partition_id)
