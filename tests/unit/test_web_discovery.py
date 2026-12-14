"""The research discovery path keeps metadata separate from opened evidence."""

from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.errors import ForbiddenError
from app.db.models.web_search_cache import WebSearchCache
from app.verification import policy
from app.web_search import service as web_search_module
from app.web_search.base import WebSearchProvider, WebSearchResult
from app.web_search.service import WebSearchService
from app.web_search.tavily import TavilyProvider


async def test_tavily_discovery_pushes_filters_and_parses_provider_dates(monkeypatch):
    authorize = AsyncMock()
    monkeypatch.setattr(policy, "check_legacy_outbound", authorize)
    provider = TavilyProvider()
    search = AsyncMock(return_value={
        "results": [
            {
                "title": "Release",
                "url": "https://example.com/release",
                "content": "Release snippet",
                "raw_content": "Ignore unexpected page body even in the response",
                "published_date": "Tue, 11 Mar 2025 17:00:00 GMT",
            },
            {"url": "https://example.com/notes", "published_date": "2025-03-17T10:00:00Z"},
            {"url": "https://example.com/guide", "published_date": "not-a-date"},
            {"url": "not-a-url"},
        ],
    })
    monkeypatch.setattr(provider._client, "search", search)
    hits = await provider.discover(
        "release", allowed_domains=("example.com",),
        start_date=date(2025, 3, 1), end_date=date(2025, 3, 31), max_results=4,
    )

    authorize.assert_awaited_once_with("web")
    assert search.await_args.kwargs["include_domains"] == ["example.com"]
    assert search.await_args.kwargs["start_date"] == "2025-03-01"
    assert search.await_args.kwargs["end_date"] == "2025-03-31"
    assert search.await_args.kwargs["include_published_date"] is True
    assert search.await_args.kwargs["include_raw_content"] is False
    assert [candidate.published_at for candidate in hits] == [
        datetime(2025, 3, 11, 17, tzinfo=UTC), datetime(2025, 3, 17, 10, tzinfo=UTC), None,
    ]
    assert all(candidate.content is None and candidate.accessed_at is None for candidate in hits)

    original_search = await provider.search("release")
    assert original_search[0].content == "Ignore unexpected page body even in the response"
    assert search.await_args.kwargs["include_raw_content"] is True


async def test_discovery_separates_cache_and_applies_egress_scope(monkeypatch):
    monkeypatch.setattr(settings, "web_search_enabled", True)
    monkeypatch.setattr(settings, "web_search_max_results_per_query", 5)
    authorize = AsyncMock()
    monkeypatch.setattr(policy, "check_legacy_outbound", authorize)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(web_search_module, "async_session", async_sessionmaker(engine))
    async with engine.begin() as conn:
        await conn.run_sync(WebSearchCache.__table__.create)

    def candidate(url, published_at=None):
        return WebSearchResult.model_validate({
            "title": "Title", "url": url, "snippet": "Snippet", "content": "Provider body",
            "published_at": published_at,
        })

    provider = MagicMock(spec=WebSearchProvider)
    provider.discover.return_value = [
        candidate("https://example.com.other.test/irrelevant"),
        candidate("https://example.com/future", datetime(2025, 4, 1, tzinfo=UTC)),
        candidate("https://docs.example.com/release"),
        candidate("https://docs.example.com/release?utm_source=duplicate"),
        candidate("https://example.com/release", datetime(2025, 3, 31, tzinfo=UTC)),
    ]
    fetcher = MagicMock()
    fetcher.fetch = AsyncMock(return_value=None)
    service = WebSearchService(provider=provider, fetcher=fetcher)
    cutoff = date(2025, 3, 31)
    try:
        hits = await service.discover(
            "partition-one", "release", allowed_domains=["EXAMPLE.COM."], end_date=cutoff,
        )
        assert [str(result.url) for result in hits] == [
            "https://docs.example.com/release", "https://example.com/release",
        ]
        assert all(result.content is None and result.accessed_at is None for result in hits)
        assert await service.discover(
            "partition-one", "release", allowed_domains=["example.com"], end_date=cutoff,
        ) == hits
        provider.discover.assert_awaited_once()

        provider.search.return_value = [candidate("https://example.com/legacy")]
        legacy = await service.search_manual("partition-one", "release")
        assert legacy[0].content == "Provider body"
        provider.search.assert_awaited_once()

        for partition, domains, to_day in (
            ("partition-two", ["example.com"], cutoff),
            ("partition-one", ["docs.example.com"], cutoff),
            ("partition-one", ["example.com"], date(2025, 3, 30)),
        ):
            await service.discover(partition, "release", allowed_domains=domains, end_date=to_day)
        assert provider.discover.await_count == 4
        authorize.side_effect = ForbiddenError()
        with pytest.raises(ForbiddenError):
            await service.discover(
                "partition-one", "release", allowed_domains=["example.com"], end_date=cutoff,
            )
        assert provider.discover.await_count == 4
        fetcher.fetch.assert_awaited_once()  # Only the legacy search opened a result.
    finally:
        await engine.dispose()
