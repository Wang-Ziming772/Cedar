"""Web search base types — Pydantic models and provider protocol."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, HttpUrl


class WebSearchResult(BaseModel):
    """A single result from a web search provider."""

    title: str
    url: HttpUrl
    snippet: str
    content: str | None = None
    provider_score: float | None = None
    published_at: datetime | None = None
    accessed_at: datetime | None = None

    model_config = ConfigDict(arbitrary_types_allowed=True)


class FetchedPage(BaseModel):
    """A page fetched and parsed by the content fetcher."""

    url: str
    final_url: str
    title: str
    content: str
    content_length: int
    mime_type: str
    fetched_at: datetime
    pdf_bytes: bytes | None = Field(default=None, exclude=True, repr=False)

    model_config = ConfigDict(arbitrary_types_allowed=True)


@runtime_checkable
class WebSearchProvider(Protocol):
    """Protocol that all web search providers must implement."""

    async def search(
        self, query: str, max_results: int = 5
    ) -> list[WebSearchResult]:
        """Execute a web search and return results."""
        ...

    async def discover(
        self,
        query: str,
        *,
        allowed_domains: Sequence[str] = (),
        start_date: date | None = None,
        end_date: date | None = None,
        max_results: int = 5,
    ) -> list[WebSearchResult]:
        """Return possible sources with provider metadata and no fetched page body."""
        ...
