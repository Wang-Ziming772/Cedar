"""Bounded, read-only lookup of exact text in authorized frozen sources."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import InvalidRequestError
from app.db.models.source import EvidenceSpan, ParseBuild, SourceVersion
from app.ingestion.structure import caption_of, table_locators
from app.retrieval.identifiers import normalized
from app.verification.access import require_member
from app.verification.contracts import VerificationNotFound
from app.verification.sources import (
    SourceNotFoundError,
    _version_query,
    map_legacy_chunk,
    resolve_build,
)

_MAX_QUERY_LENGTH = 512
_MAX_SPAN_LIMIT = 12
_SCAN_WINDOW = 2048


@dataclass(frozen=True, slots=True)
class EvidenceRead:
    version: SourceVersion
    build: ParseBuild | None
    spans: list[EvidenceSpan]
    next_offset: int | None = None
    truncated: bool = False


async def _authorized_version(
    db: AsyncSession,
    partition_id: str,
    source_version_id: str,
    *,
    user_id: str,
    knowledge_base_ids: Collection[str],
    document_ids: Collection[str] | None,
) -> SourceVersion:
    try:
        await require_member(db, partition_id, user_id)
    except VerificationNotFound as exc:
        raise SourceNotFoundError() from exc

    # Use the same live-source predicates as resolve_version without its legacy
    # registration fallback. Evidence reads must not create sources.
    version = await db.scalar(
        _version_query(partition_id, user_id=user_id).where(SourceVersion.id == source_version_id)
    )
    if version is None:
        raise SourceNotFoundError()
    if version.kind == "document" and (
        version.knowledge_base_id not in knowledge_base_ids
        or (document_ids is not None and version.document_id not in document_ids)
    ):
        raise SourceNotFoundError()
    return version


def _spans(version: SourceVersion, build: ParseBuild):
    return select(EvidenceSpan).where(
        EvidenceSpan.source_version_id == version.id,
        EvidenceSpan.parse_build_id == build.id,
    )


async def find_in_source(
    db: AsyncSession,
    partition_id: str,
    source_version_id: str,
    query: str,
    *,
    user_id: str,
    knowledge_base_ids: Collection[str],
    document_ids: Collection[str] | None = None,
    build_id: str | None = None,
    page: int | None = None,
    section: str | None = None,
    offset: int = 0,
    limit: int = 5,
    view: str = "literal",
) -> EvidenceRead:
    """Find a literal, section, table or outline with a span-ordinal cursor."""
    if (
        not query.strip() or view not in {"literal", "table", "outline", "section"}
        or len(query) > _MAX_QUERY_LENGTH
        or not 0 <= offset <= 2**31 - 1
        or not 1 <= limit <= _MAX_SPAN_LIMIT
        or (page is not None and not 1 <= page <= 2**31 - 1)
        or (section is not None and (not section.strip() or len(section) > _MAX_QUERY_LENGTH))
    ):
        raise InvalidRequestError("Invalid frozen evidence lookup.")
    version = await _authorized_version(
        db,
        partition_id,
        source_version_id,
        user_id=user_id,
        knowledge_base_ids=knowledge_base_ids,
        document_ids=document_ids,
    )
    build = await resolve_build(db, version, build_id)
    if build is None or build.status == "failed":
        return EvidenceRead(version, build, [])
    source = _spans(version, build)
    if page is not None:
        source = source.where(EvidenceSpan.locator["page"].as_integer() == page)
    if section is not None:
        source = source.where(EvidenceSpan.section == section)
    end = offset + _SCAN_WINDOW
    matching = source.where(EvidenceSpan.ordinal >= offset, EvidenceSpan.ordinal < end)
    if view == "literal":
        matching = matching.where(func.instr(EvidenceSpan.text, query) > 0)
    elif view == "section":
        key = normalized(query.strip())
        title = func.lower(func.trim(EvidenceSpan.section))
        matching = matching.where(or_(
            title == key, func.instr(title, key + " ") == 1,
            func.instr(title, key + ". ") == 1, func.instr(title, "第" + key + "节") == 1,
        ))
    elif view == "outline":
        heads = source.with_only_columns(func.min(EvidenceSpan.ordinal)).where(
            EvidenceSpan.section.is_not(None)
        ).group_by(EvidenceSpan.section)
        matching = matching.where(EvidenceSpan.ordinal.in_(heads))
    else:
        key = normalized(query.strip()).removeprefix("table").removeprefix("表").strip()
        table = matching.where(EvidenceSpan.locator["table_id"].as_string() == key)
        if await db.scalar(table.with_only_columns(EvidenceSpan.id).limit(1)) is not None:
            matching = table
        else:
            # Pre-cedar-2 immutable builds have no table IDs. Reconstruct
            # neighbors in memory, keeping their original ordinals and IDs.
            captions = matching.where(or_(
                func.instr(func.lower(EvidenceSpan.text), "table") > 0,
                func.instr(EvidenceSpan.text, "表") > 0,
            )).order_by(EvidenceSpan.ordinal).limit(120)
            hit = next((
                s for s in await db.scalars(captions)
                if (caption := caption_of(s.text)) and caption[0] == key
            ), None)
            if hit is not None:
                nearby = source.where(
                    EvidenceSpan.ordinal.between(hit.ordinal - 10, hit.ordinal + 10),
                    EvidenceSpan.ordinal >= offset,
                ).order_by(EvidenceSpan.ordinal)
                around = [s for s in await db.scalars(nearby)
                          if s.locator.get("page") == hit.locator.get("page")]
                blocks = [
                    (*(s.locator.get("bbox") or [0, 0, 0, 0]), s.text, s.ordinal, 0)
                    for s in around
                ]
                tags = table_locators(blocks)
                keep = [s.id for i, s in enumerate(around)
                        if tags.get(i, {}).get("table_id") == key or s.id == hit.id]
                matching = matching.where(EvidenceSpan.id.in_(keep))
            else:
                matching = table
    spans = list(await db.scalars(matching.order_by(EvidenceSpan.ordinal).limit(limit + 1)))
    next_offset = None
    if len(spans) > limit:
        next_offset = spans[limit - 1].ordinal + 1
    elif (
        await db.scalar(
            source.with_only_columns(EvidenceSpan.ordinal)
            .where(EvidenceSpan.ordinal >= end)
            .order_by(EvidenceSpan.ordinal)
            .limit(1)
        )
        is not None
    ):
        next_offset = end
    return EvidenceRead(version, build, spans[:limit], next_offset, next_offset is not None)


def _span_scope(span: EvidenceSpan, scope: Literal["page", "section"]) -> int | str | None:
    if scope == "section":
        return span.section or None
    page = span.locator.get("page")
    return page if type(page) is int and page > 0 else None


async def expand_evidence(
    db: AsyncSession,
    partition_id: str,
    span_id: str,
    *,
    user_id: str,
    knowledge_base_ids: Collection[str],
    document_ids: Collection[str] | None = None,
    scope: Literal["adjacent", "page", "section"] = "adjacent",
    limit: int = 5,
) -> EvidenceRead:
    """Read nearby spans from the anchor's original parse build."""
    if scope not in ("adjacent", "page", "section") or not 1 <= limit <= _MAX_SPAN_LIMIT:
        raise InvalidRequestError("Invalid frozen evidence context.")
    anchor = await db.get(EvidenceSpan, span_id)
    if anchor is None:
        raise SourceNotFoundError()
    version = await _authorized_version(
        db,
        partition_id,
        anchor.source_version_id,
        user_id=user_id,
        knowledge_base_ids=knowledge_base_ids,
        document_ids=document_ids,
    )
    build = await resolve_build(db, version, anchor.parse_build_id)
    if build is None or build.status == "failed":
        return EvidenceRead(version, build, [])
    context = _span_scope(anchor, scope) if scope != "adjacent" else None
    if scope != "adjacent" and context is None:
        return EvidenceRead(version, build, [])
    distance = 1 if scope == "adjacent" else limit + 1
    neighbors = list(
        await db.scalars(
            _spans(version, build)
            .where(
                EvidenceSpan.ordinal.between(anchor.ordinal - distance, anchor.ordinal + distance),
                EvidenceSpan.ordinal != anchor.ordinal,
            )
            .order_by(EvidenceSpan.ordinal)
        )
    )
    if scope != "adjacent":
        # Stop at the first differing section or page on each side. Identical
        # headings elsewhere in the source do not belong to this context.
        before = [span for span in neighbors if span.ordinal < anchor.ordinal]
        after = [span for span in neighbors if span.ordinal > anchor.ordinal]
        neighbors = []
        for side in (reversed(before), iter(after)):
            for span in side:
                if _span_scope(span, scope) != context:
                    break
                neighbors.append(span)
    nearest = sorted(neighbors, key=lambda span: (abs(span.ordinal - anchor.ordinal), span.ordinal))
    ordered = sorted(nearest[:limit], key=lambda span: span.ordinal)
    return EvidenceRead(version, build, ordered, truncated=len(nearest) > limit)


async def map_frozen_chunk(
    db: AsyncSession,
    partition_id: str,
    document_id: str,
    *,
    content: str,
    fingerprint: str | None,
    page: int | None,
    user_id: str,
    knowledge_base_ids: Collection[str],
    document_ids: Collection[str] | None = None,
) -> EvidenceSpan | None:
    """Resolve a legacy retrieval hit only when access and exact text identity agree."""
    if not fingerprint or not content:
        return None
    try:
        version = await _authorized_version(
            db,
            partition_id,
            document_id,
            user_id=user_id,
            knowledge_base_ids=knowledge_base_ids,
            document_ids=document_ids,
        )
    except SourceNotFoundError:
        return None
    if version.kind != "document" or version.document_id != document_id:
        return None
    return await map_legacy_chunk(
        db,
        partition_id,
        document_id,
        content=content,
        fingerprint=fingerprint,
        page=page,
    )
