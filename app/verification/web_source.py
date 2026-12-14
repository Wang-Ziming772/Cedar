"""Open an authorized web page and freeze its original body for citations."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from urllib.parse import urldefrag, urljoin, urlsplit

from app.core.errors import InvalidRequestError
from app.db.base import ensure_utc
from app.ingestion.source_parser import parse_public_pdf
from app.verification.access import authorize_outbound, live_policy, require_member
from app.verification.contracts import OutboundForbidden, web_host
from app.verification.sources import store_web_snapshot
from app.verification.store import begin_write
from app.web_search.fetcher import SafeWebFetcher

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from datetime import date, datetime

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@dataclass(frozen=True)
class FrozenWebSnapshot:
    source_version_id: str
    build_id: str | None
    url: str
    title: str
    sha256: str
    published_at: date | None
    acquired_at: datetime
    related_pdf: str | None = None


class _PaperPdfMetadata(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_head = False
        self.pdf_url: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "head":
            self.in_head = True
        elif tag == "meta" and self.in_head and self.pdf_url is None:
            attributes = dict(attrs)
            if (attributes.get("name") or "").lower() == "citation_pdf_url":
                self.pdf_url = attributes.get("content")

    def handle_endtag(self, tag: str) -> None:
        if tag == "head":
            self.in_head = False


def _related_paper_pdf(html: str, page_url: str) -> str | None:
    parser = _PaperPdfMetadata()
    parser.feed(html)
    if not parser.pdf_url:
        return None
    try:
        target = urldefrag(urljoin(page_url, parser.pdf_url.strip())).url
        # A link in a page cannot grant outbound access to another publisher.
        host = web_host(page_url)
        if host and target != page_url and len(target) <= 2048 and web_host(target) == host:
            return target
    except ValueError:
        pass
    return None


async def open_web_snapshot(
    session_factory: async_sessionmaker[AsyncSession],
    partition_id: str,
    user_id: str,
    url: str,
    *,
    authorize_url: Callable[[str], Awaitable[None]],
    authorize_redirect: Callable[[str], Awaitable[None]] | None = None,
    fetcher: SafeWebFetcher | None = None,
    pdf_only: bool = False,
    before_save: Callable[[AsyncSession, str], Awaitable[None]] | None = None,
) -> FrozenWebSnapshot | None:
    """Recheck each request and retain its frozen body only after a successful open."""
    await authorize_url(url)
    first_request = True
    guard_error: Exception | None = None

    async def authorize_request(target: str) -> None:
        nonlocal first_request, guard_error
        authorize = authorize_url if first_request else authorize_redirect or authorize_url
        try:
            await authorize(target)
        except Exception as exc:
            # The fetcher returns None when a request hook rejects dispatch.
            guard_error = exc
            raise
        first_request = False

    page = await (fetcher or SafeWebFetcher()).fetch(
        url, authorize_url=authorize_request, allow_pdf=True,
    )
    if guard_error is not None:
        raise guard_error
    if page is None or (pdf_only and (not page.pdf_bytes or page.mime_type != "application/pdf")):
        return None

    await authorize_url(page.final_url)
    pdf_parse = None
    related_pdf = None
    if page.pdf_bytes:
        pdf_parse = await asyncio.to_thread(parse_public_pdf, page.pdf_bytes)
        if "PARSE_FAILED" in pdf_parse.issues:
            return None
        if pdf_only and not pdf_parse.spans:
            raise InvalidRequestError("这份 PDF 没有可读的文字层，请检查是否加密或仅包含扫描图像。")
    elif page.mime_type in {"text/html", "application/xhtml+xml"}:
        related_pdf = _related_paper_pdf(page.content, page.final_url)
    async with session_factory() as db:
        await begin_write(db)
        if before_save:
            await before_save(db, page.final_url)
        else:
            await require_member(db, partition_id, user_id)
        title = (pdf_parse.title if pdf_parse else None) or page.title or page.final_url
        version = await store_web_snapshot(
            db,
            partition_id,
            page,
            requested_url=url,
            user_id=user_id,
            label=title[:120],
            pdf_parse=pdf_parse,
        )
        snapshot = FrozenWebSnapshot(
            source_version_id=version.id,
            build_id=version.active_build_id,
            url=page.final_url,
            title=version.original_name,
            sha256=version.sha256,
            published_at=version.published_at,
            acquired_at=ensure_utc(version.acquired_at),
            related_pdf=related_pdf,
        )
        await db.commit()
        return snapshot


# Serialize downloads initiated by the paper picker. Keep the public parser's
# page/byte limits and never schedule a vector generation for a web snapshot.
_pdf_import = asyncio.Lock()


def _public_paper_url(value: str) -> str:
    if (
        not web_host(value)
        or not value.lower().startswith("https://")
        or urlsplit(value).port not in (None, 443)
        or re.search(r"[\x00-\x20\\\x7f]", value)
    ):
        raise InvalidRequestError("请使用没有登录信息的公开 HTTPS 原文链接。")
    url = urldefrag(value).url
    parts = urlsplit(url)
    if web_host(url) == "arxiv.org" and re.fullmatch(
        r"/abs/(?:\d{4}\.\d{4,5}|[a-zA-Z.-]+/\d{7})(?:v\d+)?", parts.path
    ):
        url = parts._replace(path="/pdf/" + parts.path[5:], query="").geturl()
    return url


async def import_public_pdf(
    session_factory: async_sessionmaker[AsyncSession],
    partition_id: str,
    user_id: str,
    value: str,
) -> FrozenWebSnapshot:
    """Only a pasted URL grants access; no discovery, cloud call or document text."""
    url = _public_paper_url(value)
    async with _pdf_import:
        async with session_factory() as db:
            await require_member(db, partition_id, user_id, write=True)
            inputs = {
                "partition_policy": await live_policy(db, partition_id),
                "web_policy": {
                    "official_urls": [url],
                    "allowed_domains": [],
                    "allow_search": False,
                },
            }

        async def check(db: AsyncSession, target: str) -> None:
            await require_member(db, partition_id, user_id, write=True)
            if (
                not web_host(target)
                or not target.lower().startswith("https://")
                or urlsplit(target).port not in (None, 443)
            ):
                raise OutboundForbidden()
            authorize_outbound(
                inputs, await live_policy(db, partition_id), [], "web_open", target, url,
            )

        async def authorize(target: str) -> None:
            async with session_factory() as db:
                await check(db, target)

        result = await open_web_snapshot(
            session_factory,
            partition_id,
            user_id,
            url,
            authorize_url=authorize,
            before_save=check,
            pdf_only=True,
        )
        if not result:
            raise InvalidRequestError(
                "未能读取公开 PDF。请检查原文直链、文件大小与网络，或在资料库上传文件。"
            )
        return result
