"""Optional /rerank HTTP adapter shared by document and verification retrieval."""

from __future__ import annotations

import asyncio
import logging
from itertools import batched

import httpx

from app.core.config import settings
from app.embeddings.service import InferenceError, authorization, number, ordered_results

logger = logging.getLogger(__name__)
CANDIDATE_LIMIT = 28


class Ranking(list[int]):
    """The status belongs to one request, even when a provider handles multiple runs."""

    def __init__(self, indices: list[int], status: str) -> None:
        super().__init__(indices)
        self.status = status


class RerankerFactory:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def order(self, query: str, passages: list[str]) -> Ranking:
        original = list(range(len(passages)))
        if len(passages) < 2 or settings.reranker_provider == "none":
            return Ranking(original, "skipped")
        try:
            async with asyncio.timeout(settings.reranker_timeout_seconds):
                scores = await self._scores(query, passages)
        except (httpx.HTTPError, InferenceError, TimeoutError, ValueError) as exc:
            # A partly ranked candidate set must never replace the original RRF order.
            logger.warning("Reranking unavailable (%s), retaining RRF order.", type(exc).__name__)
            return Ranking(original, "unavailable")
        return Ranking(sorted(original, key=scores.__getitem__, reverse=True), "ok")

    async def _scores(self, query: str, passages: list[str]) -> list[float]:
        """The service must return comparable pointwise scores across batches."""
        scores = []
        async with httpx.AsyncClient(
            timeout=settings.reranker_timeout_seconds,
            headers=authorization(settings.reranker_api_key),
            follow_redirects=False,
            trust_env=False,
            transport=self._transport,
        ) as client:
            for batch in batched(passages, settings.reranker_batch_size):
                response = await client.post(
                    f"{settings.reranker_base_url}/rerank",
                    json={
                        "model": settings.reranker_model,
                        "query": query,
                        "documents": list(batch),
                        "top_n": len(batch),
                    },
                )
                rows = ordered_results(response, "results", len(batch))
                scores.extend(number(row.get("relevance_score")) for row in rows)
        return scores


reranker = RerankerFactory()
