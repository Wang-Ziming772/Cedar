"""Regression tests for bounded and SSRF-aware web fetching."""

from __future__ import annotations

import socket
from collections.abc import AsyncIterator

import httpx
import pytest

from app.web_search import fetcher as fetcher_module
from app.web_search.base import WebSearchResult
from app.web_search.fetcher import SafeWebFetcher, _is_ip_blocked, _PinnedNetworkBackend
from app.web_search.service import WebSearchService


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


class _MockFetcher(SafeWebFetcher):
    def __init__(self, transport: httpx.AsyncBaseTransport) -> None:
        super().__init__()
        self._transport = transport

    def _resolve_and_validate(self, hostname: str) -> str:
        return "93.184.216.34"

    def _build_transport(self) -> httpx.AsyncBaseTransport:
        return self._transport


def test_ssrf_filter_blocks_additional_private_address_forms() -> None:
    assert _is_ip_blocked("::ffff:127.0.0.1")
    assert _is_ip_blocked("fc00::1")
    assert _is_ip_blocked("100.64.0.1")
    assert not _is_ip_blocked("93.184.216.34")


@pytest.mark.asyncio
async def test_fetch_stops_when_chunked_body_exceeds_byte_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fetcher_module, "_MAX_BYTES", 10)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/html"},
            stream=_ChunkStream([b"123456", b"789012"]),
        )

    page = await _MockFetcher(httpx.MockTransport(handler)).fetch("https://example.com")

    assert page is None


@pytest.mark.asyncio
async def test_fetch_reports_bytes_for_bounded_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetcher_module, "_MAX_BYTES", 100)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/html; charset=utf-8"},
            stream=_ChunkStream([b"<title>Example</title>", b"content"]),
        )

    page = await _MockFetcher(httpx.MockTransport(handler)).fetch("https://example.com")

    assert page is not None
    assert page.title == "Example"
    assert page.content_length == len(b"<title>Example</title>content")


@pytest.mark.asyncio
async def test_enrichment_preserves_excerpt_when_redirect_changes_cited_page() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "docs.example.com":
            return httpx.Response(302, headers={"location": "https://updates.example.org/new"})
        return httpx.Response(
            200, headers={"content-type": "text/html"}, text="<p>Another site's content</p>"
        )

    service = WebSearchService(fetcher=_MockFetcher(httpx.MockTransport(handler)))
    result = WebSearchResult(
        title="Official announcement",
        url="https://docs.example.com/notice",
        snippet="The original search excerpt",
    )

    await service._fetch_and_enrich(result)

    assert result.content is None
    assert str(result.url) == "https://docs.example.com/notice"


@pytest.mark.asyncio
async def test_network_backend_connects_to_the_validated_dns_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
    ])

    class RecordingBackend:
        def __init__(self) -> None:
            self.host: str | None = None

        async def connect_tcp(self, host: str, _port: int, **_kwargs):
            self.host = host
            return object()

        async def sleep(self, _seconds: float) -> None:
            return None

    delegate = RecordingBackend()
    backend = _PinnedNetworkBackend(delegate)  # type: ignore[arg-type]

    await backend.connect_tcp("example.com", 443)

    assert delegate.host == "93.184.216.34"
