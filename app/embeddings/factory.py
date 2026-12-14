"""Synchronous embedding port used in worker threads by ingestion and retrieval."""

from __future__ import annotations

import math
from functools import lru_cache
from itertools import batched
from typing import Any

import httpx

from app.core.config import settings
from app.embeddings.service import InferenceError, authorization, number, ordered_results


class EmbeddingFactory:
    """No model files or external calls are needed to construct this adapter."""

    def __init__(self, *, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport

    @classmethod
    @lru_cache(maxsize=1)
    def get_instance(cls) -> EmbeddingFactory:
        return cls()

    def get_dimension(self) -> int:
        return settings.embedding_dimension

    def _vector(self, values: Any) -> list[float]:
        if not isinstance(values, list) or len(values) != self.get_dimension():
            raise InferenceError("Embedding dimension does not match EMBEDDING_DIMENSION")
        vector = [number(x) for x in values]
        norm = math.hypot(*vector)
        if not norm or not math.isfinite(norm):
            raise InferenceError("Invalid embedding norm")
        if settings.embedding_normalize:
            return [x / norm for x in vector]
        return vector

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        if settings.embedding_provider == "none":
            raise InferenceError("Embedding service is disabled")
        result = []
        try:
            with httpx.Client(
                timeout=settings.embedding_timeout_seconds,
                headers=authorization(settings.embedding_api_key),
                trust_env=False,
                follow_redirects=False,
                transport=self._transport,
            ) as client:
                for batch in batched(texts, settings.embedding_batch_size):
                    body: dict[str, Any] = {"model": settings.embedding_model, "input": list(batch)}
                    if settings.embedding_send_dimensions:
                        body["dimensions"] = self.get_dimension()
                    response = client.post(f"{settings.embedding_base_url}/embeddings", json=body)
                    rows = ordered_results(response, "data", len(batch))
                    result.extend(self._vector(row.get("embedding")) for row in rows)
        except httpx.HTTPError as exc:
            raise InferenceError(f"Embedding service failed ({type(exc).__name__})") from None
        return result

    def embed_query(self, text: str) -> list[float]:
        if "qwen3-embedding" in settings.embedding_model.casefold():
            text = f"Instruct: {settings.embedding_query_instruction}\nQuery: {text}"
        return self.embed_documents([text])[0]

    def verify_embeddings(self) -> bool:
        """Explicit connectivity check. Health and startup never call this method."""
        self.embed_query("test")
        return True
