"""DenseRetriever — vector search via Qdrant with partition + KB filtering."""

from __future__ import annotations

import asyncio

from langchain_core.documents import Document
from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from app.core.config import settings
from app.core.errors import InvalidRequestError, VectorStoreUnavailableError
from app.embeddings.factory import EmbeddingFactory
from app.embeddings.profile import vector_collection
from app.retrieval.ranking import cover_missing, merge_queries


class DenseRetriever:
    """Dense (vector) retrieval from Qdrant.

    Searches a single shared collection, filtering points by partition_id
    AND knowledge_base_id IN (...).
    """

    def __init__(
        self,
        *,
        embeddings: EmbeddingFactory | None = None,
        qdrant_client: AsyncQdrantClient | None = None,
    ) -> None:
        self._embeddings = embeddings or EmbeddingFactory.get_instance()
        self._collection_name = vector_collection()
        self._qdrant: AsyncQdrantClient | None = qdrant_client

    async def _get_client(self) -> AsyncQdrantClient:
        """Return (or lazily create) the async Qdrant client."""
        if self._qdrant is None:
            self._qdrant = AsyncQdrantClient(
                url=settings.qdrant_url,
                api_key=settings.qdrant_api_key or None,
            )
        return self._qdrant

    async def retrieve(
        self,
        queries: list[str],
        partition_id: str,
        knowledge_base_ids: list[str],
        *,
        document_ids: list[str] | None = None,
        top_k: int = 12,
        cover_documents: bool = False,
    ) -> list[Document]:
        """Search Qdrant for relevant chunks.

        Args:
            queries: One or more query strings to embed and search.
            partition_id: Partition to filter on (MUST be non-empty).
            knowledge_base_ids: KB IDs to filter on (MUST be non-empty).
            document_ids: Optional exact document IDs to constrain retrieval to.
            top_k: Number of results per query string.
            cover_documents: Fill missing user-selected sources using the same query vector.

        Returns:
            Deduplicated list of langchain Document objects, sorted by score desc.

        Raises:
            InvalidRequestError: If partition_id or knowledge_base_ids is empty.
            VectorStoreUnavailableError: If Qdrant is unreachable.
        """
        if not partition_id:
            raise InvalidRequestError("partition_id must not be empty")
        if not knowledge_base_ids:
            raise InvalidRequestError("knowledge_base_ids must not be empty")
        if not queries or document_ids == []:
            return []

        # Build search filter
        must_filters: list[models.Condition] = [
            models.FieldCondition(
                key="partition_id",
                match=models.MatchValue(value=partition_id),
            ),
            models.FieldCondition(
                key="knowledge_base_id",
                match=models.MatchAny(any=knowledge_base_ids),
            ),
        ]
        if document_ids:
            must_filters.append(
                models.FieldCondition(
                    key="document_id",
                    match=models.MatchAny(any=document_ids),
                )
            )

        qdrant_filter = models.Filter(must=must_filters)

        async def _lookup(
            query: str, query_vector: list[float], scope: models.Filter, limit: int,
        ) -> list[Document]:
            client = await self._get_client()
            try:
                response = await client.query_points(
                    collection_name=self._collection_name,
                    query=query_vector,
                    query_filter=scope,
                    limit=limit,
                    with_payload=True,
                    with_vectors=False,
                )
            except UnexpectedResponse as e:
                raise VectorStoreUnavailableError(
                    f"Qdrant search failed: {e}"
                ) from e

            docs: list[Document] = []
            for point in response.points:
                payload = point.payload or {}
                docs.append(
                    Document(
                        id=point.id,
                        page_content=payload.get("content", ""),
                        metadata={
                            "chunk_id": payload.get("chunk_id", point.id),
                            "partition_id": payload.get("partition_id", ""),
                            "knowledge_base_id": payload.get("knowledge_base_id", ""),
                            "document_id": payload.get("document_id", ""),
                            "chunk_index": payload.get("chunk_index", 0),
                            "source_name": payload.get("source_name", ""),
                            "page": payload.get("page"),
                            "section": payload.get("section"),
                            "content_sha256": payload.get("content_sha256", ""),
                            "token_count": payload.get("token_count", 0),
                            "score": point.score,
                            "query_matches": [query],
                        },
                    )
                )
            return docs

        vectors: dict[str, list[float]] = {}

        async def _search_one(query: str) -> list[Document]:
            vector = await asyncio.to_thread(self._embeddings.embed_query, query)
            results = await _lookup(query, vector, qdrant_filter, top_k)
            vectors[query] = vector
            return results

        # Run all queries in parallel
        tasks = [_search_one(q) for q in queries]
        all_result_lists = await asyncio.gather(*tasks, return_exceptions=True)

        successful: list[list[Document]] = []
        for result in all_result_lists:
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, list):
                successful.append(result)
        if not successful:
            raise VectorStoreUnavailableError("Dense retrieval failed for all queries.")
        hits = merge_queries(successful, partial=len(successful) != len(queries))
        if not cover_documents:
            return hits
        primary = next(query for query in queries if query in vectors)

        async def _extra(target: str) -> list[Document]:
            scope = models.Filter(must=[*must_filters, models.FieldCondition(
                key="document_id", match=models.MatchValue(value=target),
            )])
            return await _lookup(primary, vectors[primary], scope, min(2, top_k))

        return await cover_missing(hits, document_ids, _extra)

    async def retrieve_adjacent_chunks(
        self,
        *,
        anchors: list[dict[str, object]],
        partition_id: str,
        knowledge_base_ids: list[str],
        document_ids: list[str] | None = None,
    ) -> list[Document]:
        """Read the current chunks immediately surrounding selected evidence."""
        if not anchors or not partition_id or not knowledge_base_ids or document_ids == []:
            return []
        allowed_documents = {str(value) for value in document_ids or []}
        # This is only local reading context, never a document-wide scan.
        # Bound it to two documents and two anchors per document so broad
        # answers do not turn this optional enhancement into an unbounded read.
        by_document: dict[str, dict[int, None]] = {}
        for anchor in anchors:
            document_id = str(anchor.get("document_id") or "")
            index = anchor.get("chunk_index")
            if not document_id or type(index) is not int or index < 0:
                continue
            if allowed_documents and document_id not in allowed_documents:
                continue
            if document_id not in by_document:
                if len(by_document) >= 2:
                    continue
                by_document[document_id] = {}
            by_document[document_id][index] = None
        if not by_document:
            return []

        client = await self._get_client() if settings.embedding_provider != "none" else None
        allowed_kbs = {str(value) for value in knowledge_base_ids}
        docs: list[Document] = []
        for document_id, selected in by_document.items():
            # A run of consecutive hits may surround both top-ranked chunks.
            # Only spend the two lookups on edges with a possible new neighbor.
            indexes = [
                i for i in selected
                if (i > 0 and i - 1 not in selected) or i + 1 not in selected
            ][:2]
            if client is None:
                from app.retrieval.sparse import FTSIndex

                neighbors = sorted({j for i in indexes for j in (i - 1, i, i + 1) if j >= 0})
                docs.extend(await asyncio.to_thread(
                    FTSIndex().read_chunks, partition_id, knowledge_base_ids,
                    [document_id], indexes=neighbors,
                ))
                continue
            ranges: list[models.Condition] = [
                models.FieldCondition(
                    key="chunk_index",
                    range=models.Range(gte=max(0, index - 1), lte=index + 1),
                )
                for index in indexes
            ]
            try:
                points, _next_offset = await client.scroll(
                    collection_name=self._collection_name,
                    scroll_filter=models.Filter(
                        must=[
                            models.FieldCondition(
                                key="partition_id",
                                match=models.MatchValue(value=partition_id),
                            ),
                            models.FieldCondition(
                                key="knowledge_base_id",
                                match=models.MatchAny(any=knowledge_base_ids),
                            ),
                            models.FieldCondition(
                                key="document_id",
                                match=models.MatchValue(value=document_id),
                            ),
                        ],
                        should=ranges,
                    ),
                    limit=max(12, len(indexes) * 3),
                    with_payload=True,
                    with_vectors=False,
                )
            except UnexpectedResponse as exc:
                raise VectorStoreUnavailableError(
                    f"Qdrant adjacent chunk lookup failed: {exc}"
                ) from exc
            for point in points:
                payload = point.payload or {}
                if str(payload.get("knowledge_base_id") or "") not in allowed_kbs:
                    continue
                docs.append(
                    Document(
                        id=point.id,
                        page_content=payload.get("content", ""),
                        metadata={
                            "chunk_id": payload.get("chunk_id", point.id),
                            "partition_id": payload.get("partition_id", ""),
                            "knowledge_base_id": payload.get("knowledge_base_id", ""),
                            "document_id": payload.get("document_id", ""),
                            "chunk_index": payload.get("chunk_index", 0),
                            "source_name": payload.get("source_name", ""),
                            "page": payload.get("page"),
                            "section": payload.get("section"),
                            "content_sha256": payload.get("content_sha256", ""),
                            "token_count": payload.get("token_count", 0),
                            "score": 0.0,
                            "query_matches": [],
                        },
                    )
                )
        return docs

    async def retrieve_exact_chunks(
        self,
        *,
        chunk_ids: list[str],
        partition_id: str,
        knowledge_base_ids: list[str],
        document_ids: list[str] | None = None,
    ) -> list[Document]:
        """Read exact current chunks without embedding a new query."""
        if not chunk_ids or not partition_id or not knowledge_base_ids or document_ids == []:
            return []
        if settings.embedding_provider == "none":
            from app.retrieval.sparse import FTSIndex

            return await asyncio.to_thread(
                FTSIndex().read_chunks, partition_id, knowledge_base_ids,
                document_ids, chunk_ids=chunk_ids,
            )
        client = await self._get_client()
        try:
            points = await client.retrieve(
                collection_name=self._collection_name,
                ids=chunk_ids,
                with_payload=True,
                with_vectors=False,
            )
        except UnexpectedResponse as exc:
            raise VectorStoreUnavailableError(
                f"Qdrant exact chunk lookup failed: {exc}"
            ) from exc

        allowed_documents = {str(value) for value in document_ids or []}
        allowed_kbs = {str(value) for value in knowledge_base_ids}
        docs: list[Document] = []
        for point in points:
            payload = point.payload or {}
            if (
                str(payload.get("partition_id") or "") != partition_id
                or str(payload.get("knowledge_base_id") or "") not in allowed_kbs
                or (
                    allowed_documents
                    and str(payload.get("document_id") or "") not in allowed_documents
                )
            ):
                continue
            docs.append(
                Document(
                    id=point.id,
                    page_content=payload.get("content", ""),
                    metadata={
                        "chunk_id": payload.get("chunk_id", point.id),
                        "partition_id": payload.get("partition_id", ""),
                        "knowledge_base_id": payload.get("knowledge_base_id", ""),
                        "document_id": payload.get("document_id", ""),
                        "chunk_index": payload.get("chunk_index", 0),
                        "source_name": payload.get("source_name", ""),
                        "page": payload.get("page"),
                        "section": payload.get("section"),
                        "content_sha256": payload.get("content_sha256", ""),
                        "token_count": payload.get("token_count", 0),
                        "score": 0.0,
                        "query_matches": [],
                    },
                )
            )
        return docs
