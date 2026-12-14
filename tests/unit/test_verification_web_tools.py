"""Verify that website discovery hints and frozen verification evidence stay separate."""

from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.core.errors import WebSearchUnavailableError
from app.db.models.partition import Partition
from app.db.models.partition_member import PartitionMember
from app.db.models.source import SourceVersion
from app.db.models.user import User
from app.verification import engine
from app.verification.contracts import OutboundForbidden
from app.verification.sources import list_spans
from app.verification.web_source import open_web_snapshot
from app.web_search.base import FetchedPage, WebSearchResult

ORIGIN = "https://docs.example.com/start"
FINAL = "https://docs.example.com/release"


async def test_verification_discovers_only_on_approved_host_and_public_term(monkeypatch):
    async def step(_key, operation, *, outbound, web_target):
        assert outbound == "web_search"
        assert web_target == "docs.example.com"
        return await operation()

    term = "public product release"
    context = SimpleNamespace(
        partition_id="partition",
        inputs={"web_policy": {"public_terms": [term]}, "as_of": "2024-03-07"},
        step=step,
    )
    discover = AsyncMock(
        return_value=[
            WebSearchResult(title="Subdomain", url="https://a.docs.example.com/", snippet="lead"),
            WebSearchResult(title="Official", url=FINAL, snippet="undated lead"),
            WebSearchResult(title="Other", url="https://other.example.com/", snippet="lead"),
        ]
    )
    monkeypatch.setattr(settings, "web_search_enabled", True)
    monkeypatch.setattr(engine, "WebSearchService", lambda: SimpleNamespace(discover=discover))

    with pytest.raises(OutboundForbidden):
        await engine._discover(context, "not in the public term list", "docs.example.com")
    discover.assert_not_awaited()
    assert await engine._discover(context, term, "docs.example.com") == [FINAL]
    discover.assert_awaited_once_with(
        "partition", term, allowed_domains=("docs.example.com",),
        end_date=date(2024, 3, 7), max_results=4,
    )

    discover.side_effect = WebSearchUnavailableError()
    with pytest.raises(WebSearchUnavailableError):
        await engine._discover(context, term, "docs.example.com")

    monkeypatch.setattr(settings, "web_search_enabled", False)
    discover.reset_mock()
    assert await engine._discover(context, term, "docs.example.com") == []
    discover.assert_not_awaited()


@pytest.mark.parametrize("reject_redirect", [False, True])
async def test_open_web_snapshot_stores_only_an_authorized_original(
    test_db, monkeypatch, tmp_path, reject_redirect
):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    test_db.add(User(id="reader", username="reader", display_name="Reader", password_hash="x"))
    test_db.add(Partition(id="partition", name="Partition", slug="test", created_by="reader"))
    test_db.add(PartitionMember(partition_id="partition", user_id="reader", role="viewer"))
    await test_db.commit()
    sessions = async_sessionmaker(test_db.bind, expire_on_commit=False)
    body = (
        '<meta property="article:published_time" content="2024-01-03T12:00:00Z">'
        "<main><h1>Release</h1><p>Original evidence from the official site.</p></main>"
    )
    acquired_at = datetime(2026, 2, 10, tzinfo=UTC)
    calls: list[tuple[str, str]] = []

    async def authorize_url(url: str) -> None:
        calls.append(("check", url))

    async def authorize_redirect(url: str) -> None:
        calls.append(("redirect", url))
        if reject_redirect:
            raise OutboundForbidden()

    async def fetch(url, *, authorize_url, allow_pdf):
        assert allow_pdf
        try:
            await authorize_url(url)
            await authorize_url(FINAL)
        except OutboundForbidden:
            return None  # Match SafeWebFetcher stopping a rejected request hook.
        return FetchedPage(
            url=url,
            final_url=FINAL,
            title="Release",
            content=body,
            content_length=len(body),
            mime_type="text/html",
            fetched_at=acquired_at,
        )

    async def open_snapshot():
        return await open_web_snapshot(
            sessions,
            "partition",
            "reader",
            ORIGIN,
            authorize_url=authorize_url,
            authorize_redirect=authorize_redirect,
            fetcher=SimpleNamespace(fetch=fetch),
        )

    if reject_redirect:
        with pytest.raises(OutboundForbidden):
            await open_snapshot()
        assert await test_db.scalar(select(SourceVersion.id)) is None
        return

    snapshot = await open_snapshot()
    assert snapshot is not None
    assert snapshot.published_at == date(2024, 1, 3)
    assert snapshot.acquired_at == acquired_at
    assert snapshot.url == FINAL
    assert calls == [("check", ORIGIN), ("check", ORIGIN), ("redirect", FINAL), ("check", FINAL)]
    spans = await list_spans(
        test_db, "partition", snapshot.source_version_id,
        build_id=snapshot.build_id, user_id="reader",
    )
    assert any("Original evidence from the official site." in span.text for span in spans)
