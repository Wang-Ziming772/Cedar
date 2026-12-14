"""Immutable source intake and partition-scoped evidence reads."""

from __future__ import annotations

import asyncio
import hashlib
import os
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit, urlunsplit
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import and_, false, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import AppError, InvalidRequestError, KnowledgeBaseNotFoundError
from app.db.models.document import Document
from app.db.models.knowledge_base import KnowledgeBase
from app.db.models.partition import Partition
from app.db.models.source import EvidenceSpan, ParseBuild, Source, SourceVersion
from app.ingestion.source_parser import (
    PARSER_VERSION,
    ParsedSource,
    parse_document,
    parse_public_pdf,
    parse_web,
)
from app.verification.web_dates import web_publication_date
from app.web_search.base import FetchedPage


class SourceNotFoundError(AppError):
    status_code = 404
    code = "SOURCE_NOT_FOUND"
    message = "Source or evidence is unavailable in this partition."


class SourceOriginalUnavailableError(AppError):
    status_code = 410
    code = "SOURCE_ORIGINAL_UNAVAILABLE"
    message = "The frozen original could not be verified."


def digest(data: bytes | str) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


def _id(namespace: str, value: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"cedar:{namespace}:{value}"))


def _live_document_conditions(partition_id: str):
    return (
        Document.partition_id == partition_id,
        Document.status != "deleting",
        or_(Document.error_code.is_(None), Document.error_code != "DELETE_CLEANUP_FAILED"),
        KnowledgeBase.partition_id == partition_id,
        Partition.status == "active",
    )


def _version_query(partition_id: str, *, user_id: str | None = None):
    return (
        select(SourceVersion)
        .join(Source, Source.id == SourceVersion.source_id)
        .join(Partition, Partition.id == SourceVersion.partition_id)
        .outerjoin(Document, Document.id == SourceVersion.document_id)
        .outerjoin(KnowledgeBase, KnowledgeBase.id == SourceVersion.knowledge_base_id)
        .where(
            SourceVersion.partition_id == partition_id,
            Source.partition_id == partition_id,
            Partition.status == "active",
            or_(
                and_(
                    SourceVersion.kind == "web",
                    Source.kind == "web",
                    Source.owner_user_id == user_id if user_id else false(),
                    SourceVersion.document_id.is_(None),
                    SourceVersion.knowledge_base_id.is_(None),
                ),
                and_(
                    SourceVersion.kind == "document",
                    Source.kind == "document",
                    SourceVersion.knowledge_base_id == Source.knowledge_base_id,
                    Document.knowledge_base_id == SourceVersion.knowledge_base_id,
                    Document.sha256 == SourceVersion.sha256,
                    *_live_document_conditions(partition_id),
                ),
            ),
        )
        .execution_options(populate_existing=True)
    )


async def _document(db: AsyncSession, partition_id: str, document_id: str) -> Document | None:
    return await db.scalar(
        select(Document)
        .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
        .join(Partition, Partition.id == Document.partition_id)
        .where(Document.id == document_id, *_live_document_conditions(partition_id))
        .execution_options(populate_existing=True)
    )


async def register_document(db: AsyncSession, doc: Document) -> SourceVersion:
    """Register the first version in the document upload transaction."""
    await db.execute(
        insert(Source)
        .values(
            id=doc.id,
            partition_id=doc.partition_id,
            knowledge_base_id=doc.knowledge_base_id,
            kind="document",
            identity=doc.id,
        )
        .on_conflict_do_nothing()
    )
    await db.execute(
        insert(SourceVersion)
        .values(
            id=doc.id,
            source_id=doc.id,
            partition_id=doc.partition_id,
            knowledge_base_id=doc.knowledge_base_id,
            document_id=doc.id,
            kind="document",
            original_name=doc.original_name,
            mime_type=doc.mime_type,
            label=doc.original_name,
            sha256=doc.sha256,
            acquired_at=doc.created_at,
            status="pending",
        )
        .on_conflict_do_nothing()
    )
    version = await db.get(SourceVersion, doc.id)
    assert version is not None
    return version


async def resolve_version(
    db: AsyncSession,
    partition_id: str,
    version_id: str,
    *,
    user_id: str | None = None,
) -> SourceVersion:
    """Resolve metadata within a partition whose membership the caller has already checked."""
    version = await db.scalar(
        _version_query(partition_id, user_id=user_id).where(SourceVersion.id == version_id)
    )
    if version is not None:
        return version
    doc = await _document(db, partition_id, version_id)
    if doc is not None and await db.get(SourceVersion, doc.id) is None:
        return await register_document(db, doc)
    raise SourceNotFoundError()


async def list_versions(
    db: AsyncSession,
    partition_id: str,
    *,
    kb_id: str | None = None,
    offset: int = 0,
    limit: int = 100,
    public_pdfs_for: str | None = None,
) -> list[SourceVersion]:
    statement = _version_query(partition_id, user_id=public_pdfs_for)
    if public_pdfs_for is not None:
        statement = statement.where(
            SourceVersion.kind == "web",
            SourceVersion.mime_type == "application/pdf",
            SourceVersion.status.in_(("ready", "partial")),
            SourceVersion.active_build_id.is_not(None),
        )
    if kb_id:
        kb = await db.get(KnowledgeBase, kb_id)
        if kb is None or kb.partition_id != partition_id:
            raise KnowledgeBaseNotFoundError()
        statement = statement.where(SourceVersion.knowledge_base_id == kb_id)
    return list(
        await db.scalars(
            statement.order_by(SourceVersion.acquired_at.desc(), SourceVersion.id.desc())
            .offset(offset)
            .limit(limit)
        )
    )


async def resolve_build(
    db: AsyncSession,
    version: SourceVersion,
    build_id: str | None = None,
) -> ParseBuild | None:
    if build_id is None:
        build_id = version.active_build_id
    if build_id is None:
        return None
    build = await db.get(ParseBuild, build_id)
    if build is None or build.source_version_id != version.id:
        raise SourceNotFoundError()
    return build


async def list_spans(
    db: AsyncSession,
    partition_id: str,
    version_id: str,
    *,
    build_id: str | None = None,
    user_id: str | None = None,
    offset: int = 0,
    limit: int | None = None,
) -> list[EvidenceSpan]:
    version = await resolve_version(db, partition_id, version_id, user_id=user_id)
    build = await resolve_build(db, version, build_id)
    if build is None:
        return []
    return list(
        await db.scalars(
            select(EvidenceSpan)
            .where(
                EvidenceSpan.source_version_id == version.id,
                EvidenceSpan.parse_build_id == build.id,
            )
            .order_by(EvidenceSpan.ordinal)
            .offset(offset)
            .limit(limit)
        )
    )


async def get_span(
    db: AsyncSession,
    partition_id: str,
    span_id: str,
    *,
    user_id: str | None = None,
) -> EvidenceSpan:
    span = await db.get(EvidenceSpan, span_id)
    if span is None:
        raise SourceNotFoundError()
    await resolve_version(db, partition_id, span.source_version_id, user_id=user_id)
    return span


async def map_legacy_chunk(
    db: AsyncSession,
    partition_id: str,
    document_id: str,
    *,
    content: str,
    fingerprint: str | None,
    page: int | None,
) -> EvidenceSpan | None:
    """Link a legacy point only when its full digest and frozen location agree."""
    if not fingerprint or digest(content) != fingerprint:
        return None
    version = await db.scalar(_version_query(partition_id).where(SourceVersion.id == document_id))
    if version is None or not version.active_build_id or not version.original_path:
        return None
    by_digest = select(EvidenceSpan).where(
        EvidenceSpan.source_version_id == version.id,
        EvidenceSpan.parse_build_id == version.active_build_id,
        EvidenceSpan.sha256 == fingerprint,
    )
    if page is not None:
        by_digest = by_digest.where(EvidenceSpan.locator["page"].as_integer() == page)
    candidates = list(await db.scalars(by_digest.limit(2)))
    return candidates[0] if len(candidates) == 1 else None


def _checked_path(relative: str, partition_id: str) -> Path:
    root = settings.files_path.resolve()
    partition_root = (root / partition_id).resolve()
    path = (root / relative).resolve()
    if (
        partition_root.parent != root
        or not path.is_relative_to(partition_root)
        or path == partition_root
    ):
        raise SourceOriginalUnavailableError()
    return path


def _write_asset(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temp_path = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _verified_read(relative: str, partition_id: str, expected: str) -> bytes:
    try:
        path = _checked_path(relative, partition_id)
        cap = settings.max_upload_mb * 1024 * 1024
        with path.open("rb") as stream:
            data = stream.read(cap + 1)
    except OSError as exc:
        raise SourceOriginalUnavailableError() from exc
    if len(data) > cap or digest(data) != expected:
        raise SourceOriginalUnavailableError()
    return data


async def read_original(version: SourceVersion) -> bytes:
    if version.original_path is None:
        raise SourceOriginalUnavailableError()
    return await asyncio.to_thread(
        _verified_read, version.original_path, version.partition_id, version.sha256
    )


async def _publish_parse(
    db: AsyncSession,
    version: SourceVersion,
    parsed: ParsedSource,
    asset_path: str | None,
    *,
    shadow_only: bool = False,
) -> ParseBuild:
    build_id = _id("parse", f"{version.id}:{PARSER_VERSION}")
    await db.execute(
        insert(ParseBuild)
        .values(
            id=build_id,
            source_version_id=version.id,
            parser_version=PARSER_VERSION,
            status=parsed.status,
            coverage=parsed.coverage,
        )
        .on_conflict_do_nothing()
    )
    build = await db.get(ParseBuild, build_id)
    assert build is not None
    rows = []
    for ordinal, span in enumerate(parsed.spans):
        fingerprint = digest(span.text)
        rows.append(
            {
                "id": _id("span", f"{build.id}:{ordinal}:{fingerprint}"),
                "source_version_id": version.id,
                "parse_build_id": build.id,
                "ordinal": ordinal,
                "section": span.section,
                "locator": span.locator,
                "text": span.text,
                "sha256": fingerprint,
            }
        )
    if rows:
        await db.execute(insert(EvidenceSpan).on_conflict_do_nothing(), rows)
    if shadow_only or (
        version.active_generation_id is not None and version.active_build_id != build.id
    ):
        # Keep the previously validated parse and index paired until the shadow build passes.
        return build
    fields = {
        "status": build.status,
        "coverage": build.coverage,
        "original_path": asset_path,
        "active_build_id": build.id,
    }
    if version.active_build_id != build.id:
        fields["active_generation_id"] = None
    await db.execute(update(SourceVersion).where(SourceVersion.id == version.id).values(**fields))
    await db.refresh(version)
    return build


async def comparison_build(db: AsyncSession, version: SourceVersion, pinned: str) -> str:
    """Get line geometry for an older PDF without touching its active vector generation."""
    if not version.original_path or not pinned:
        return pinned
    public = version.kind == "web"
    if public and version.mime_type != "application/pdf":
        return pinned
    if not public and not version.original_name.casefold().endswith(".pdf"):
        return pinned
    current = await resolve_build(db, version, pinned)
    if not current or current.parser_version == PARSER_VERSION:
        return pinned
    existing = await db.get(ParseBuild, _id("parse", f"{version.id}:{PARSER_VERSION}"))
    if existing is not None:
        return existing.id if existing.status == "ready" else pinned
    try:
        content = await read_original(version)
    except SourceOriginalUnavailableError:
        return pinned
    if public:
        parsed = await asyncio.to_thread(parse_public_pdf, content)
    else:
        parsed = await asyncio.to_thread(parse_document, content, ".pdf")
    if parsed.status != "ready" and not (parsed.status == current.status == "partial"):
        return pinned
    build = await _publish_parse(db, version, parsed, version.original_path, shadow_only=True)
    return build.id


def _freeze_document(
    *,
    stored_path: str,
    partition_id: str,
    expected: str,
    asset_path: str,
    extension: str,
) -> ParsedSource:
    try:
        data = _verified_read(asset_path, partition_id, expected)
    except SourceOriginalUnavailableError:
        data = _verified_read(stored_path, partition_id, expected)
        _write_asset(_checked_path(asset_path, partition_id), data)
    return parse_document(data, extension)


async def prepare_document_version(
    db: AsyncSession,
    partition_id: str,
    version_id: str,
) -> SourceVersion:
    """Verify and freeze current parser output; reuse a committed successful build."""
    version = await resolve_version(db, partition_id, version_id)
    if version.document_id is None:
        return version
    current = await resolve_build(db, version)
    if current is not None and current.parser_version == PARSER_VERSION:
        return version
    existing = await db.get(ParseBuild, _id("parse", f"{version.id}:{PARSER_VERSION}"))
    if existing is not None:
        return version
    doc = await _document(db, partition_id, version.document_id)
    if doc is None:
        raise SourceNotFoundError()
    extension = Path(version.original_name).suffix.lower()
    asset_dir = f"{partition_id}/{doc.knowledge_base_id}/{doc.id}/.verification"
    asset_path = f"{asset_dir}/original{extension}"
    try:
        parsed = await asyncio.to_thread(
            _freeze_document,
            stored_path=doc.stored_path,
            partition_id=partition_id,
            expected=version.sha256,
            asset_path=asset_path,
            extension=extension,
        )
    except SourceOriginalUnavailableError:
        # The original can be restored from a backup and retried without changing the version.
        if current is None:
            coverage = ParsedSource([], issues=("ORIGINAL_MISSING_OR_CHANGED",)).coverage
            version.status = "failed"
            version.coverage = coverage
            await db.flush()
        return version
    version = await resolve_version(db, partition_id, version_id)
    await _publish_parse(db, version, parsed, asset_path)
    return version


async def attach_document_version(
    db: AsyncSession,
    partition_id: str,
    source_id: str,
    document_id: str,
    label: str,
    *,
    published_at: date | None = None,
    effective_at: date | None = None,
    date_provenance: dict | None = None,
) -> SourceVersion:
    doc = await _document(db, partition_id, document_id)
    source = await db.get(Source, source_id)
    if (
        doc is None
        or source is None
        or source.partition_id != partition_id
        or source.kind != "document"
        or source.knowledge_base_id != doc.knowledge_base_id
        or await db.scalar(
            _version_query(partition_id).where(SourceVersion.source_id == source_id).limit(1)
        )
        is None
    ):
        raise SourceNotFoundError()
    if not label.strip():
        raise InvalidRequestError("A version label is required.")
    label = label.strip()
    version_id = _id("document-version", f"{source.id}:{document_id}:{doc.sha256}:{label}")
    await db.execute(
        insert(SourceVersion)
        .values(
            id=version_id,
            source_id=source.id,
            partition_id=partition_id,
            knowledge_base_id=doc.knowledge_base_id,
            document_id=doc.id,
            kind="document",
            original_name=doc.original_name,
            mime_type=doc.mime_type,
            label=label,
            sha256=doc.sha256,
            published_at=published_at,
            effective_at=effective_at,
            date_provenance=date_provenance or {},
            status="pending",
        )
        .on_conflict_do_nothing()
    )
    version = await db.scalar(
        _version_query(partition_id).where(
            SourceVersion.source_id == source_id,
            SourceVersion.label == label,
            SourceVersion.sha256 == doc.sha256,
        )
    )
    if version is None:
        raise SourceNotFoundError()
    if (
        version.published_at != published_at
        or version.effective_at != effective_at
        or version.date_provenance != (date_provenance or {})
    ):
        raise InvalidRequestError("That version already has different date metadata.")
    return version


async def store_web_snapshot(
    db: AsyncSession,
    partition_id: str,
    fetched: FetchedPage,
    *,
    user_id: str,
    requested_url: str | None = None,
    label: str | None = None,
    pdf_parse: ParsedSource | None = None,
) -> SourceVersion:
    """Freeze the body returned by an already authorized, bounded official fetch."""
    if (
        await db.scalar(
            select(Partition.id).where(Partition.id == partition_id, Partition.status == "active")
        )
        is None
    ):
        raise SourceNotFoundError()
    requested_url = requested_url or fetched.url
    identity_parts = urlsplit(requested_url)
    if identity_parts.scheme not in {"http", "https"} or not identity_parts.hostname:
        raise InvalidRequestError("A public HTTP or HTTPS source URL is required.")
    is_pdf = fetched.mime_type == "application/pdf"
    if (is_pdf and not fetched.pdf_bytes) or fetched.mime_type not in {
        "text/html", "application/xhtml+xml", "text/plain", "application/pdf",
    }:
        raise InvalidRequestError("The official source did not return supported content.")
    identity = urlunsplit(
        (
            identity_parts.scheme,
            identity_parts.netloc.lower(),
            identity_parts.path or "/",
            identity_parts.query,
            "",
        )
    )
    body = fetched.pdf_bytes if is_pdf and fetched.pdf_bytes else fetched.content.encode("utf-8")
    fingerprint = digest(body)
    owner_identity = f"{user_id}:{identity}"
    source_id = _id("official-source", f"{partition_id}:{owner_identity}")
    version_id = _id("official-version", f"{source_id}:{fingerprint}")
    existing = await db.scalar(
        _version_query(partition_id, user_id=user_id).where(SourceVersion.id == version_id)
    )
    if existing is not None:
        return existing
    asset_name = "original.pdf" if is_pdf else "snapshot.txt"
    asset_path = f"{partition_id}/.web-sources/{source_id}/{version_id}/{asset_name}"
    parsed: ParsedSource
    if pdf_parse is not None and is_pdf:
        parsed = pdf_parse
    elif is_pdf:
        parsed = await asyncio.to_thread(parse_public_pdf, body)
    else:
        parsed = await asyncio.to_thread(parse_web, fetched.content, fetched.mime_type)
    published_at: date | None = None
    date_provenance: dict = {}
    if fetched.mime_type in {"text/html", "application/xhtml+xml"}:
        published_at, date_provenance = await asyncio.to_thread(
            web_publication_date, fetched.content, fetched.final_url
        )
    await db.execute(
        insert(Source)
        .values(
            id=source_id,
            partition_id=partition_id,
            kind="web",
            identity=owner_identity,
            owner_user_id=user_id,
        )
        .on_conflict_do_nothing()
    )
    await db.execute(
        insert(SourceVersion)
        .values(
            id=version_id,
            source_id=source_id,
            partition_id=partition_id,
            kind="web",
            original_name=(parsed.title or fetched.title or fetched.final_url)[:255],
            mime_type=fetched.mime_type,
            label=(label or fetched.fetched_at.isoformat())[:120],
            sha256=fingerprint,
            acquired_at=fetched.fetched_at,
            requested_url=requested_url,
            final_url=fetched.final_url,
            published_at=published_at,
            date_provenance=date_provenance,
            status="pending",
        )
        .on_conflict_do_nothing()
    )
    version = await resolve_version(db, partition_id, version_id, user_id=user_id)
    await asyncio.to_thread(_write_asset, _checked_path(asset_path, partition_id), body)
    await _publish_parse(db, version, parsed, asset_path)
    return version
