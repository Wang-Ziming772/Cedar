"""WebSearchService — orchestrated web search with caching, fetching, and normalization."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult

from app.core.config import settings
from app.core.errors import ForbiddenError, InvalidRequestError, WebSearchUnavailableError
from app.db.base import ensure_utc, new_uuid
from app.db.models.web_search_cache import WebSearchCache
from app.db.session import async_session
from app.verification.contracts import normalized_host, web_host
from app.web_search.base import WebSearchProvider, WebSearchResult
from app.web_search.fetcher import SafeWebFetcher
from app.web_search.normalizer import WebContentNormalizer
from app.web_search.tavily import TavilyProvider


def _normalize_query(provider: str, query: str, max_results: int) -> str:
    """Normalize a query for cache key computation."""
    import re
    import unicodedata
    text = unicodedata.normalize("NFC", query.lower().strip())
    text = re.sub(r"\s+", " ", text)
    return f"{provider}:{max_results}:{text}"


def _hash_query(provider: str, normalized: str) -> str:
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _serialize_results(results: list[WebSearchResult]) -> dict:
    """Serialize WebSearchResult list to JSON-compatible dict for cache storage."""
    items = []
    for r in results:
        items.append({
            "title": r.title,
            "url": str(r.url),
            "snippet": r.snippet,
            "content": r.content,
            "provider_score": r.provider_score,
            "published_at": r.published_at.isoformat() if r.published_at else None,
            "accessed_at": r.accessed_at.isoformat() if r.accessed_at else None,
        })
    return {"results": items}


def _deserialize_results(data: dict) -> list[WebSearchResult]:
    """Deserialize cached JSON back to WebSearchResult list."""
    results: list[WebSearchResult] = []
    for item in data.get("results", []):
        results.append(
            WebSearchResult(
                title=item.get("title", ""),
                url=item.get("url", ""),
                snippet=item.get("snippet", ""),
                content=item.get("content"),
                provider_score=item.get("provider_score"),
                published_at=(
                    datetime.fromisoformat(item["published_at"])
                    if item.get("published_at")
                    else None
                ),
                accessed_at=(
                    datetime.fromisoformat(item["accessed_at"])
                    if item.get("accessed_at")
                    else None
                ),
            )
        )
    return results


class WebSearchService:
    """Orchestrates web search with caching, fetching, and normalization."""

    def __init__(
        self,
        *,
        provider: WebSearchProvider | None = None,
        fetcher: SafeWebFetcher | None = None,
        normalizer: WebContentNormalizer | None = None,
    ) -> None:
        self._provider = provider or TavilyProvider()
        self._fetcher = fetcher or SafeWebFetcher()
        self._normalizer = normalizer or WebContentNormalizer()
        self._cache_ttl = timedelta(hours=settings.web_search_cache_ttl_hours)

    async def discover(
        self,
        partition_id: str,
        query: str,
        *,
        allowed_domains: Iterable[str] = (),
        start_date: date | None = None,
        end_date: date | None = None,
        max_results: int = 5,
    ) -> list[WebSearchResult]:
        """Find search candidates without opening pages or caching page bodies.

        Provider dates are advisory. An undated candidate may still be opened
        and checked against the original page by the caller.
        """
        from app.verification.policy import check_legacy_outbound

        if not settings.web_search_enabled:
            raise WebSearchUnavailableError("Web search is disabled.")
        if start_date and end_date and start_date > end_date:
            raise InvalidRequestError("The search start date must precede the end date.")
        try:
            domains = tuple(sorted({normalized_host(domain) for domain in allowed_domains}))
        except UnicodeError as exc:
            raise InvalidRequestError("The search scope must use valid domains.") from exc
        if any(not domain or web_host(f"https://{domain}/") != domain for domain in domains):
            raise InvalidRequestError("The search scope must use valid domains.")

        limit = min(max_results, settings.web_search_max_results_per_query)
        if not query.strip() or limit <= 0:
            return []

        await check_legacy_outbound("web")
        key = json.dumps([
            _normalize_query("tavily:discovery", query, limit),
            domains,
            start_date.isoformat() if start_date else None,
            end_date.isoformat() if end_date else None,
        ])
        query_hash = _hash_query("tavily", key)
        cached = await self._get_cache(partition_id, "tavily", query_hash)
        if cached is None:
            try:
                async with asyncio.timeout(settings.web_search_timeout_seconds):
                    hits = await self._provider.discover(
                        query,
                        allowed_domains=domains,
                        start_date=start_date,
                        end_date=end_date,
                        max_results=limit,
                    )
            except ForbiddenError:
                raise
            except Exception as exc:
                raise WebSearchUnavailableError("Web discovery failed.") from exc
        else:
            hits = cached

        candidates: list[WebSearchResult] = []
        seen: set[str] = set()
        for hit in hits:
            url = str(hit.url)
            host = web_host(url)
            if not host or (
                domains
                and not any(host == domain or host.endswith(f".{domain}") for domain in domains)
            ):
                continue
            if hit.published_at:
                day = hit.published_at.date()
                if (start_date and day < start_date) or (end_date and day > end_date):
                    continue
            canonical = self._normalizer.canonicalize_url(url)
            if canonical in seen:
                continue
            seen.add(canonical)
            snippet = self._normalizer.normalize(hit.snippet)
            candidates.append(hit.model_copy(update={
                "title": self._normalizer.normalize(hit.title)[:300],
                "snippet": snippet[:settings.web_scoring_chunk_chars],
                "content": None,
                "accessed_at": None,
            }))
            if len(candidates) == limit:
                break

        if cached is None:
            await self._set_cache(partition_id, "tavily", query_hash, candidates)
        return candidates

    # ── Main search entry point ─────────────────────────────────────

    async def search(
        self,
        partition_id: str,
        queries: list[str],
        *,
        max_results_per_query: int | None = None,
        max_pages: int | None = None,
    ) -> list[dict[str, Any]]:
        """Execute web search across multiple queries, returning evidence dicts.

        For each query:
        1. Check partition-scoped cache
        2. If miss: call Tavily, write to cache
        3. Merge all results, deduplicate by canonical URL
        4. Fetch missing page content via SafeWebFetcher
        5. Normalize text content
        6. Build evidence dicts

        Args:
            partition_id: Partition for cache scope.
            queries: List of query strings.
            max_results_per_query: Max results per provider call (default from settings).
            max_pages: Max pages to fetch and include (default from settings).

        Returns:
            List of evidence dicts ready for the agent pipeline.
        """
        max_results = max_results_per_query or settings.web_search_max_results_per_query
        max_pgs = max_pages or settings.web_search_max_pages

        # Phase 1: Execute all searches (cache-aware)
        all_results: list[WebSearchResult] = []
        seen_urls: set[str] = set()
        query_matches_by_url: dict[str, list[str]] = {}

        for query in queries:
            results = await self._search_single(partition_id, query, max_results)
            for r in results:
                canonical = self._normalizer.canonicalize_url(str(r.url))
                matches = query_matches_by_url.setdefault(canonical, [])
                if query not in matches:
                    matches.append(query)
                if canonical not in seen_urls:
                    seen_urls.add(canonical)
                    all_results.append(r)

        if not all_results:
            return []

        # Cap to max_pages while preserving at least one representative per query.
        if len(all_results) > max_pgs:
            selected_results: list[WebSearchResult] = []
            selected_urls: set[str] = set()
            for query in queries:
                representative = next((
                    item
                    for item in all_results
                    if query in query_matches_by_url.get(
                        self._normalizer.canonicalize_url(str(item.url)), []
                    )
                    and self._normalizer.canonicalize_url(str(item.url)) not in selected_urls
                ), None)
                if representative is not None:
                    canonical = self._normalizer.canonicalize_url(str(representative.url))
                    selected_urls.add(canonical)
                    selected_results.append(representative)
                if len(selected_results) >= max_pgs:
                    break
            for item in all_results:
                if len(selected_results) >= max_pgs:
                    break
                canonical = self._normalizer.canonicalize_url(str(item.url))
                if canonical not in selected_urls:
                    selected_urls.add(canonical)
                    selected_results.append(item)
            all_results = selected_results

        # Phase 2: Fetch missing content in parallel
        fetch_tasks = []
        for r in all_results:
            if not r.content or len(r.content or "") < 100:
                fetch_tasks.append(self._fetch_and_enrich(r))
            else:
                fetch_tasks.append(asyncio.sleep(0))  # no-op

        await asyncio.gather(*fetch_tasks, return_exceptions=True)

        # Phase 3: Build evidence dicts
        evidence_list: list[dict[str, Any]] = []
        for r in all_results:
            text = r.content or r.snippet or ""
            normalized = self._normalizer.normalize(text)
            if not normalized.strip():
                continue

            canonical = self._normalizer.canonicalize_url(str(r.url))
            evidence_list.append({
                "title": r.title,
                "url": str(r.url),
                "snippet": r.snippet,
                "content": normalized,
                "provider_score": r.provider_score,
                "published_at": r.published_at.isoformat() if r.published_at else None,
                "accessed_at": (
                    r.accessed_at.isoformat()
                    if r.accessed_at
                    else datetime.now(UTC).isoformat()
                ),
                "source": "web",
                "query_matches": query_matches_by_url.get(canonical, []),
            })

        return evidence_list

    async def _search_single(
        self, partition_id: str, query: str, max_results: int
    ) -> list[WebSearchResult]:
        """Execute a single provider search with cache check/write."""
        normalized = _normalize_query("tavily", query, max_results)
        query_hash = _hash_query("tavily", normalized)

        # Check cache
        cached = await self._get_cache(partition_id, "tavily", query_hash)
        if cached is not None:
            return cached

        # Provider search
        try:
            results = await self._provider.search(query, max_results=max_results)
        except Exception as exc:
            raise WebSearchUnavailableError(
                f"Web search provider failed for query: {query[:100]}"
            ) from exc

        # Write cache
        await self._set_cache(partition_id, "tavily", query_hash, results)

        return results

    async def _fetch_and_enrich(self, result: WebSearchResult) -> None:
        """Fetch page content and enrich the WebSearchResult in place."""
        try:
            page = await self._fetcher.fetch(str(result.url))
            if page and page.content:
                requested = self._normalizer.canonicalize_url(str(result.url))
                fetched = self._normalizer.canonicalize_url(page.final_url)
                # Keep the provider's excerpt if a redirect changes the cited resource.
                if requested.partition("://")[2] == fetched.partition("://")[2]:
                    result.content = page.content
                    result.accessed_at = datetime.now(UTC)
        except Exception:
            pass  # Silently skip — keep existing content/snippet

    # ── Manual search ───────────────────────────────────────────────

    async def search_manual(
        self, partition_id: str, query: str, max_results: int = 5
    ) -> list[WebSearchResult]:
        """Execute a partition-scoped search with the normal cache and fetch policy."""
        try:
            evidence = await self.search(
                partition_id, [query], max_results_per_query=max_results,
                max_pages=min(max_results, settings.web_search_max_pages),
            )
            return [
                WebSearchResult(
                    title=item["title"], url=item["url"],
                    snippet=item.get("snippet", ""), content=item.get("content"),
                    provider_score=item.get("provider_score"),
                    published_at=item.get("published_at"), accessed_at=item.get("accessed_at"),
                )
                for item in evidence
            ]
        except Exception as exc:
            raise WebSearchUnavailableError(
                f"Web search provider failed for query: {query[:100]}"
            ) from exc

    # ── Cache operations ────────────────────────────────────────────

    async def _get_cache(
        self, partition_id: str, provider: str, query_hash: str
    ) -> list[WebSearchResult] | None:
        """Retrieve cached results if not expired."""
        async with async_session() as db:
            result = await db.execute(
                select(WebSearchCache).where(
                    WebSearchCache.partition_id == partition_id,
                    WebSearchCache.provider == provider,
                    WebSearchCache.query_hash == query_hash,
                )
            )
            entry = result.scalar_one_or_none()
            if entry is None:
                return None

            if ensure_utc(entry.expires_at) < datetime.now(UTC):
                # Expired — delete and return None
                await db.delete(entry)
                await db.commit()
                return None

            return _deserialize_results(entry.results_json)

    async def _set_cache(
        self,
        partition_id: str,
        provider: str,
        query_hash: str,
        results: list[WebSearchResult],
    ) -> None:
        """Write results to cache (upsert)."""
        now = datetime.now(UTC)
        expires = now + self._cache_ttl

        async with async_session() as db:
            statement = sqlite_insert(WebSearchCache).values(
                id=new_uuid(),
                partition_id=partition_id,
                provider=provider,
                query_hash=query_hash,
                results_json=_serialize_results(results),
                expires_at=expires,
                created_at=now,
            )
            statement = statement.on_conflict_do_update(
                index_elements=["partition_id", "provider", "query_hash"],
                set_={
                    "results_json": statement.excluded.results_json,
                    "expires_at": statement.excluded.expires_at,
                },
            )
            await db.execute(statement)
            await db.commit()

    async def clear_cache_for_partition(self, partition_id: str) -> int:
        """Delete all cache entries for a partition. Returns count deleted."""
        async with async_session() as db:
            result = cast(CursorResult[Any], await db.execute(
                delete(WebSearchCache).where(
                    WebSearchCache.partition_id == partition_id
                )
            ))
            await db.commit()
            return result.rowcount or 0

    # ── Stats ───────────────────────────────────────────────────────

    async def get_stats(self, partition_id: str) -> dict[str, Any]:
        """Return web search statistics for a partition.

        Includes: today_search_count, source_count, cache_hit_rate, status.
        """
        async with async_session() as db:
            now = datetime.now(UTC)
            today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

            # Total cache entries for this partition
            total = await db.scalar(
                select(func.count()).where(
                    WebSearchCache.partition_id == partition_id
                )
            ) or 0

            # Today's entries
            today_count = await db.scalar(
                select(func.count()).where(
                    WebSearchCache.partition_id == partition_id,
                    WebSearchCache.created_at >= today_start,
                )
            ) or 0

            # Estimate source count (distinct URLs from cached results)
            # This is approximate — we count distinct URL entries cached today
            unique_sources = today_count  # Simplified: one cache entry per query

            # Cache hit rate (approximate)
            total_hits = await db.scalar(
                select(func.count()).where(
                    WebSearchCache.partition_id == partition_id,
                    WebSearchCache.expires_at > now,
                )
            ) or 0
            cache_hit_rate = (total_hits / total) if total > 0 else 0.0

            return {
                "today_search_count": today_count,
                "source_count": unique_sources,
                "cache_hit_rate": round(cache_hit_rate, 2),
                "status": "ready" if settings.web_search_enabled else "disabled",
            }

    # ── History ─────────────────────────────────────────────────────

    async def get_history(
        self,
        partition_id: str,
        cursor: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Return paginated web search history for a partition.

        Returns dict with: items (list), total, next_cursor.
        """
        async with async_session() as db:
            # Base query
            base = select(WebSearchCache).where(
                WebSearchCache.partition_id == partition_id,
            )

            if cursor:
                # Cursor-based pagination: created_at < cursor
                try:
                    cursor_dt = datetime.fromisoformat(cursor)
                    base = base.where(WebSearchCache.created_at < cursor_dt)
                except (ValueError, TypeError):
                    pass

            base = base.order_by(WebSearchCache.created_at.desc())

            # Total count
            total_result = await db.execute(
                select(func.count()).where(
                    WebSearchCache.partition_id == partition_id,
                )
            )
            total = total_result.scalar() or 0

            # Fetch page
            result = await db.execute(base.limit(limit + 1))
            entries = result.scalars().all()

            has_more = len(entries) > limit
            items = entries[:limit]

            history_items = []
            for entry in items:
                history_items.append({
                    "id": entry.id,
                    "query_hash": entry.query_hash,
                    "provider": entry.provider,
                    "result_count": len(entry.results_json.get("results", [])),
                    "created_at": entry.created_at.isoformat(),
                    "expires_at": entry.expires_at.isoformat(),
                })

            next_cursor = None
            if has_more and items:
                next_cursor = items[-1].created_at.isoformat()

            return {
                "items": history_items,
                "total": total,
                "next_cursor": next_cursor,
            }
