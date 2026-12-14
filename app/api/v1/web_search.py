"""Web search API endpoints (§13.8)."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.api.deps import (
    PartitionScope,
    get_partition_scope,
)
from app.core.config import settings
from app.core.errors import InvalidRetrievalModeError
from app.verification.policy import check_legacy_outbound, legacy_egress
from app.web_search.service import WebSearchService

router = APIRouter(tags=["web-search"])


# ── Request / Response schemas ──────────────────────────────────────

class ManualSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)
    max_results: int = Field(default=5, ge=1, le=10)


class WebSearchResultItem(BaseModel):
    title: str
    url: str
    snippet: str
    content: str | None = None
    provider_score: float | None = None
    published_at: str | None = None
    accessed_at: str | None = None


class ManualSearchResponse(BaseModel):
    query: str
    results: list[WebSearchResultItem]
    total: int


class StatsResponse(BaseModel):
    today_search_count: int
    source_count: int
    cache_hit_rate: float
    status: str


class HistoryItem(BaseModel):
    id: str
    query_hash: str
    provider: str
    result_count: int
    created_at: str
    expires_at: str


class HistoryResponse(BaseModel):
    items: list[HistoryItem]
    total: int
    next_cursor: str | None = None


# ── Dependency: check web search enabled ────────────────────────────

def _check_web_search_enabled() -> None:
    """Raise InvalidRetrievalModeError if web search is disabled."""
    if not settings.web_search_enabled:
        raise InvalidRetrievalModeError()


def _get_web_search_service() -> WebSearchService:
    """Return a WebSearchService instance."""
    return WebSearchService()


# ── Endpoints ───────────────────────────────────────────────────────

@router.get(
    "/partitions/{partition_id}/web-search/stats",
    response_model=StatsResponse,
)
async def get_web_search_stats(
    partition_id: str,
    scope: PartitionScope = Depends(get_partition_scope),
) -> dict:
    """Get web search usage statistics for a partition."""
    _check_web_search_enabled()
    service = _get_web_search_service()
    return await service.get_stats(partition_id)


@router.get(
    "/partitions/{partition_id}/web-search/history",
    response_model=HistoryResponse,
)
async def get_web_search_history(
    partition_id: str,
    cursor: str | None = None,
    limit: int = 20,
    scope: PartitionScope = Depends(get_partition_scope),
) -> dict:
    """Get paginated web search history for a partition."""
    _check_web_search_enabled()
    service = _get_web_search_service()
    return await service.get_history(partition_id, cursor=cursor, limit=limit)


@router.post(
    "/partitions/{partition_id}/web-search",
    response_model=ManualSearchResponse,
    dependencies=[Depends(legacy_egress)],
)
async def manual_web_search(
    partition_id: str,
    body: ManualSearchRequest,
    scope: PartitionScope = Depends(get_partition_scope),
) -> dict:
    """Execute a manual web search (no caching, no LLM, no answer generation).

    Returns raw search results from the configured provider.
    """
    _check_web_search_enabled()
    service = _get_web_search_service()
    await check_legacy_outbound("web")
    results = await service.search_manual(
        partition_id=partition_id,
        query=body.query,
        max_results=body.max_results,
    )

    items = [
        WebSearchResultItem(
            title=r.title,
            url=str(r.url),
            snippet=r.snippet,
            content=r.content,
            provider_score=r.provider_score,
            published_at=r.published_at.isoformat() if r.published_at else None,
            accessed_at=r.accessed_at.isoformat() if r.accessed_at else None,
        )
        for r in results
    ]

    return {
        "query": body.query,
        "results": items,
        "total": len(items),
    }
