"""Safe web content fetcher with SSRF protection and IP filtering."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpcore
import httpx

from app.core.config import settings
from app.web_search.base import FetchedPage

# ── Blocked IP ranges ──────────────────────────────────────────────

_BLOCKED_NETWORKS: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = [
    ipaddress.IPv4Network("127.0.0.0/8"),       # loopback
    ipaddress.IPv4Network("10.0.0.0/8"),        # private
    ipaddress.IPv4Network("172.16.0.0/12"),     # private
    ipaddress.IPv4Network("192.168.0.0/16"),    # private
    ipaddress.IPv4Network("169.254.0.0/16"),    # link-local
    ipaddress.IPv4Network("100.64.0.0/10"),     # carrier-grade NAT
    ipaddress.IPv4Network("0.0.0.0/8"),         # current network
    ipaddress.IPv6Network("::1/128"),            # IPv6 loopback
    ipaddress.IPv6Network("fe80::/10"),          # IPv6 link-local
    ipaddress.IPv6Network("fc00::/7"),           # IPv6 unique-local
]

_BLOCKED_ADDRESSES: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [
    ipaddress.IPv4Address("169.254.169.254"),  # cloud metadata
    ipaddress.IPv6Address("fd00::169:254:169:254"),  # cloud metadata v6
]

_LOCALHOST_NAMES = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}
_ALLOWED_MIME_PREFIXES = ("text/html", "text/plain")
_MAX_BYTES = settings.web_page_max_bytes
_PDF_MIME = "application/pdf"
_PDF_CANDIDATE_MIMES = {_PDF_MIME, "application/octet-stream", ""}
_PDF_SIGNATURE = b"%PDF-"
_MAX_PDF_BYTES = 15 * 1024 * 1024


def _is_ip_blocked(ip_str: str) -> bool:
    """Check if an IP address falls into a blocked range."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True  # Can't parse — block

    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped

    for blocked in _BLOCKED_ADDRESSES:
        if addr == blocked:
            return True

    return any(addr in network for network in _BLOCKED_NETWORKS)


def _is_hostname_blocked(hostname: str) -> bool:
    """Check if a hostname matches known-blocked names."""
    return hostname.lower() in _LOCALHOST_NAMES


def _resolve_public_ips(hostname: str) -> list[str]:
    """Resolve a host once and return only after every answer is validated."""
    if _is_hostname_blocked(hostname):
        raise ValueError(f"Blocked hostname: {hostname}")

    info = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
    ips = sorted({str(sockaddr[0]) for _, _, _, _, sockaddr in info})
    if not ips:
        raise ValueError(f"Could not resolve hostname: {hostname}")
    for ip in ips:
        if _is_ip_blocked(ip):
            raise ValueError(f"Blocked IP: {ip} for host {hostname}")
    return ips


class SafeWebFetcher:
    """Fetch web pages with SSRF protection, rate limiting, and content validation.

    Blocks: localhost, loopback, link-local, private, cloud metadata, and 0.0.0.0/8.
    Only http/https schemes. Validates IPs after DNS and after each redirect.
    Redirect and response-size limits are configured; MIME types remain restricted.
    PDF downloads require opt-in and a recognizable PDF header.
    """

    def __init__(self) -> None:
        self._timeout = httpx.Timeout(
            timeout=settings.web_search_timeout_seconds,
            connect=settings.web_fetch_connect_timeout_seconds,
        )

    def _validate_url(self, url: str) -> None:
        """Raise ValueError if URL scheme or hostname is blocked."""
        parsed = urlparse(url)

        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"Blocked scheme: {parsed.scheme}")

        if _is_hostname_blocked(parsed.hostname or ""):
            raise ValueError(f"Blocked hostname: {parsed.hostname}")

    def _resolve_and_validate(self, hostname: str) -> str:
        """Resolve DNS and validate all returned IPs. Returns primary IP string."""
        return _resolve_public_ips(hostname)[0]

    def _response_type_and_limit(
        self, response: httpx.Response, *, allow_pdf: bool,
    ) -> tuple[str, int] | None:
        content_type = response.headers.get("content-type", "")
        mime_type = content_type.split(";")[0].strip().lower()

        if allow_pdf and mime_type in _PDF_CANDIDATE_MIMES:
            # HTTP decoding can inflate a compressed chunk before we can count it.
            if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
                return None
            mime_type = _PDF_MIME
            max_bytes = min(_MAX_PDF_BYTES, settings.max_upload_mb * 1024 * 1024)
        elif mime_type.startswith(_ALLOWED_MIME_PREFIXES):
            max_bytes = _MAX_BYTES
        else:
            return None

        content_length = response.headers.get("content-length")
        if content_length:
            try:
                if not 0 <= int(content_length) <= max_bytes:
                    return None
            except ValueError:
                return None

        return mime_type, max_bytes

    @asynccontextmanager
    async def _stream(
        self, client: httpx.AsyncClient, url: str, *, allow_pdf: bool,
    ) -> AsyncIterator[httpx.Response]:
        headers = {"User-Agent": "Cedar-AgenticRAG/1.0"}
        if allow_pdf:
            headers["Accept-Encoding"] = "identity"
        request = client.build_request("GET", url, headers=headers)
        # Close redirect responses without buffering their bodies.
        for _ in range(settings.web_fetch_max_redirects + 1):
            response = await client.send(request, stream=True)
            try:
                if response.next_request is None:
                    yield response
                    return
                request = response.next_request
            finally:
                await response.aclose()
        raise httpx.TooManyRedirects("Exceeded maximum allowed redirects.", request=request)

    async def fetch(
        self,
        url: str,
        *,
        authorize_url: Callable[[str], Awaitable[None]] | None = None,
        allow_pdf: bool = False,
    ) -> FetchedPage | None:
        """Safely fetch a web page or, when requested, the bytes of a PDF.

        Returns a FetchedPage on success, or None on any failure
        (never raises — all errors are silently swallowed).
        """
        try:
            self._validate_url(url)
            parsed = urlparse(url)
            hostname = parsed.hostname or ""
            await asyncio.to_thread(self._resolve_and_validate, hostname)
        except (ValueError, socket.gaierror, OSError):
            return None

        async def authorize_request(request: httpx.Request) -> None:
            from app.verification.policy import check_legacy_outbound

            await check_legacy_outbound("web")
            if authorize_url:
                await authorize_url(str(request.url))
            self._validate_url(str(request.url))

        # httpx executes request hooks before every dispatch, including redirect hops.
        limits = httpx.Limits(
            max_keepalive_connections=settings.web_fetch_max_connections,
            max_connections=settings.web_fetch_max_connections,
        )

        try:
            async with asyncio.timeout(
                settings.web_search_timeout_seconds if allow_pdf else None
            ), httpx.AsyncClient(
                timeout=self._timeout,
                limits=limits,
                headers={"Accept-Language": "en-US,en;q=0.9"},
                cookies=None,
                event_hooks={"request": [authorize_request]},
                transport=self._build_transport(),
            ) as client, self._stream(client, url, allow_pdf=allow_pdf) as response:
                response.raise_for_status()

                final_parsed = urlparse(str(response.url))
                final_hostname = final_parsed.hostname or ""
                if _is_hostname_blocked(final_hostname):
                    return None
                try:
                    await asyncio.to_thread(
                        self._resolve_and_validate, final_hostname
                    )
                except (ValueError, socket.gaierror, OSError):
                    return None

                response_type = self._response_type_and_limit(response, allow_pdf=allow_pdf)
                if response_type is None:
                    return None
                mime_type, max_bytes = response_type
                is_pdf = mime_type == _PDF_MIME

                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > max_bytes:
                        return None
                    body.extend(chunk)
                    if is_pdf and not _PDF_SIGNATURE.startswith(body[: len(_PDF_SIGNATURE)]):
                        return None
                if is_pdf and len(body) < len(_PDF_SIGNATURE):
                    return None

                raw_body = bytes(body)
                content = ""
                if not is_pdf:
                    content = raw_body.decode(response.encoding or "utf-8", errors="replace")
                return FetchedPage(
                    url=url,
                    final_url=str(response.url),
                    title=self._extract_title(content),
                    content=content,
                    content_length=len(body),
                    mime_type=mime_type,
                    fetched_at=datetime.now(UTC),
                    pdf_bytes=raw_body if is_pdf else None,
                )
        except Exception:
            return None

    def _build_transport(self) -> httpx.AsyncBaseTransport:
        """Build transport that validates IPs on connect."""
        return _ValidatingTransport()

    def _extract_title(self, html: str) -> str:
        """Extract <title> from HTML content."""
        import re
        match = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
        if match:
            title = match.group(1).strip()
            # Decode common HTML entities roughly
            title = title.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
            title = title.replace("&quot;", '"').replace("&#39;", "'")
            return title
        return ""


class _PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Resolve, validate, and connect to the same IP to prevent DNS rebinding."""

    def __init__(self, backend: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._backend = backend or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> Any:
        ips = await asyncio.to_thread(_resolve_public_ips, host)
        return await self._backend.connect_tcp(
            ips[0],
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> Any:
        raise OSError("Unix sockets are disabled for web fetching.")

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class _ValidatingTransport(httpx.AsyncHTTPTransport):
    """HTTP transport whose network backend pins validated DNS answers."""

    def __init__(self) -> None:
        super().__init__()
        # HTTPX does not currently expose a custom resolver. HTTPcore does; replacing
        # the pool backend preserves the original hostname for Host/SNI while the TCP
        # connection uses the validated address.
        self._pool._network_backend = _PinnedNetworkBackend()
