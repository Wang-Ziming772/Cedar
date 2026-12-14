"""Tests for bounded PDF downloads through the existing safe web fetcher."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from app.web_search import fetcher as fetcher_module
from app.web_search.fetcher import SafeWebFetcher

_URL = "https://example.com/resource"
_PDF = b"%PDF-1.7\nmock PDF bytes\n%%EOF"


class _RecordingStream(httpx.AsyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self.chunks = chunks
        self.read_count = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.read_count += 1
            yield chunk


@pytest.fixture
def fetcher(monkeypatch: pytest.MonkeyPatch) -> SafeWebFetcher:
    monkeypatch.setattr(SafeWebFetcher, "_resolve_and_validate", lambda *_args: "93.184.216.34")
    return SafeWebFetcher()


def _install_transport(
    monkeypatch: pytest.MonkeyPatch,
    fetcher: SafeWebFetcher,
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    monkeypatch.setattr(fetcher, "_build_transport", lambda: httpx.MockTransport(handler))


@pytest.mark.asyncio
@pytest.mark.parametrize("mime_type", ["application/pdf", "application/octet-stream", ""])
async def test_pdf_fetch_requires_opt_in_and_returns_bytes(
    monkeypatch: pytest.MonkeyPatch, fetcher: SafeWebFetcher, mime_type: str,
) -> None:
    encodings: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        encodings.append(request.headers["accept-encoding"])
        return httpx.Response(
            200, headers={"content-type": mime_type}, stream=_RecordingStream(_PDF[:2], _PDF[2:]),
        )

    _install_transport(monkeypatch, fetcher, handler)

    assert await fetcher.fetch(_URL) is None
    page = await fetcher.fetch(_URL, allow_pdf=True)

    assert page is not None
    assert page.pdf_bytes == _PDF
    assert page.content == ""
    assert page.content_length == len(_PDF)
    assert page.mime_type == "application/pdf"
    assert "pdf_bytes" not in page.model_dump()
    assert encodings[-1] == "identity"


@pytest.mark.asyncio
@pytest.mark.parametrize("mime_type", ["application/pdf", "application/octet-stream"])
async def test_pdf_fetch_rejects_mismatched_signatures(
    monkeypatch: pytest.MonkeyPatch, fetcher: SafeWebFetcher, mime_type: str,
) -> None:
    stream = _RecordingStream(b"<html>Not a PDF</html>", _PDF)
    _install_transport(
        monkeypatch, fetcher,
        lambda _: httpx.Response(200, headers={"content-type": mime_type}, stream=stream),
    )

    assert await fetcher.fetch(_URL, allow_pdf=True) is None
    assert stream.read_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "expected_reads"),
    [
        ({"content-length": "9999"}, 0),
        ({"content-encoding": "gzip"}, 0),
        ({}, 2),
    ],
)
async def test_pdf_fetch_checks_headers_and_streaming_limits(
    monkeypatch: pytest.MonkeyPatch,
    fetcher: SafeWebFetcher,
    headers: dict[str, str],
    expected_reads: int,
) -> None:
    monkeypatch.setattr(fetcher_module, "_MAX_PDF_BYTES", 12)
    stream = _RecordingStream(_PDF[:10], _PDF[10:], b"unread")
    _install_transport(monkeypatch, fetcher, lambda _: httpx.Response(
        200, headers={"content-type": "application/pdf", **headers}, stream=stream,
    ))

    assert await fetcher.fetch(_URL, allow_pdf=True) is None
    assert stream.read_count == expected_reads


@pytest.mark.asyncio
async def test_pdf_fetch_uses_the_configured_upload_limit(
    monkeypatch: pytest.MonkeyPatch, fetcher: SafeWebFetcher,
) -> None:
    monkeypatch.setattr(fetcher_module.settings, "max_upload_mb", 1)
    stream = _RecordingStream(_PDF)
    _install_transport(monkeypatch, fetcher, lambda _: httpx.Response(
        200, headers={"content-type": "application/pdf", "content-length": "1048577"},
        stream=stream,
    ))

    assert await fetcher.fetch(_URL, allow_pdf=True) is None
    assert stream.read_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("redirect_allowed", [True, False])
async def test_pdf_fetch_authorizes_redirect_before_dispatch_without_reading_its_body(
    monkeypatch: pytest.MonkeyPatch, fetcher: SafeWebFetcher, redirect_allowed: bool,
) -> None:
    target = "https://cdn.example.com/paper.pdf"
    redirect_body = _RecordingStream(b"redirect body")
    authorized: list[str] = []
    dispatched: list[str] = []

    async def authorize(url: str) -> None:
        authorized.append(url)
        if url == target and not redirect_allowed:
            raise ValueError("Unauthorized redirect")

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        assert authorized[-1] == url
        dispatched.append(url)
        if url == _URL:
            return httpx.Response(302, headers={"location": target}, stream=redirect_body)
        return httpx.Response(200, headers={"content-type": "application/pdf"}, content=_PDF)

    _install_transport(monkeypatch, fetcher, handler)

    page = await fetcher.fetch(_URL, authorize_url=authorize, allow_pdf=True)

    assert authorized == [_URL, target]
    assert redirect_body.read_count == 0
    if redirect_allowed:
        assert dispatched == [_URL, target]
        assert page is not None
        assert page.final_url == target
    else:
        assert dispatched == [_URL]
        assert page is None


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["http://127.0.0.1/paper.pdf", "file:///paper.pdf"])
async def test_pdf_fetch_blocks_unsafe_redirects(
    monkeypatch: pytest.MonkeyPatch, fetcher: SafeWebFetcher, target: str,
) -> None:
    dispatched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        dispatched.append(str(request.url))
        return httpx.Response(302, headers={"location": target})

    _install_transport(monkeypatch, fetcher, handler)

    assert await fetcher.fetch(_URL, allow_pdf=True) is None
    assert dispatched == [_URL]


@pytest.mark.asyncio
async def test_pdf_fetch_stops_at_the_configured_redirect_limit(
    monkeypatch: pytest.MonkeyPatch, fetcher: SafeWebFetcher,
) -> None:
    monkeypatch.setattr(fetcher_module.settings, "web_fetch_max_redirects", 1)
    dispatched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        dispatched.append(str(request.url))
        return httpx.Response(302, headers={"location": f"/redirect/{len(dispatched)}"})

    _install_transport(monkeypatch, fetcher, handler)

    assert await fetcher.fetch(_URL, allow_pdf=True) is None
    assert dispatched == [_URL, "https://example.com/redirect/1"]
