"""Tavily web search provider implementation."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime

from pydantic import ValidationError
from tavily import AsyncTavilyClient

from app.core.config import settings
from app.web_search.base import WebSearchProvider, WebSearchResult


def _published_date(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    try:
        published = datetime.fromisoformat(value)
    except ValueError:
        try:
            published = parsedate_to_datetime(value)
        except (ValueError, OverflowError):
            return None
    return published if published.tzinfo is not None else published.replace(tzinfo=UTC)


class TavilyProvider(WebSearchProvider):
    """Tavily Search API provider using the official async client.

    NOTE: Only payload["results"] is used — the provider's "answer" field is
    NEVER consumed, even when populated.
    """

    def __init__(self) -> None:
        self._client = AsyncTavilyClient(
            api_key=settings.tavily_api_key.get_secret_value(),
        )

    async def search(
        self, query: str, max_results: int = 5
    ) -> list[WebSearchResult]:
        """Execute the existing search with raw content for the chat and manual paths."""
        return await self._search(query, max_results=max_results, include_raw_content=True)

    async def discover(
        self,
        query: str,
        *,
        allowed_domains: Sequence[str] = (),
        start_date: date | None = None,
        end_date: date | None = None,
        max_results: int = 5,
    ) -> list[WebSearchResult]:
        return await self._search(
            query,
            max_results=max_results,
            include_raw_content=False,
            allowed_domains=allowed_domains,
            start_date=start_date,
            end_date=end_date,
        )

    async def _search(
        self,
        query: str,
        *,
        max_results: int,
        include_raw_content: bool,
        allowed_domains: Sequence[str] = (),
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> list[WebSearchResult]:
        from app.verification.policy import check_legacy_outbound

        await check_legacy_outbound("web")
        raw = await self._client.search(
            query=query,
            search_depth="advanced",
            max_results=max_results,
            include_answer=False,
            include_raw_content=include_raw_content,
            include_images=False,
            include_image_descriptions=False,
            include_domains=list(allowed_domains) or None,
            start_date=start_date.isoformat() if start_date else None,
            end_date=end_date.isoformat() if end_date else None,
            **({"include_published_date": True} if not include_raw_content else {}),
        )

        results: list[WebSearchResult] = []
        accessed = datetime.now(UTC) if include_raw_content else None

        for item in raw.get("results", []):
            if not isinstance(item, dict):
                continue
            try:
                results.append(
                    WebSearchResult.model_validate({
                        "title": item.get("title") or "",
                        "url": item.get("url"),
                        "snippet": item.get("content") or "",
                        "content": item.get("raw_content") if include_raw_content else None,
                        "provider_score": item.get("score"),
                        "published_at": _published_date(item.get("published_date")),
                        "accessed_at": accessed,
                    })
                )
            except ValidationError:
                continue

        return results
