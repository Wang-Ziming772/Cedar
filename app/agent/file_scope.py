"""Explicit per-message document selection is a hard boundary on local evidence."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from itertools import batched

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.named_documents import AvailableDocument, NamedDocumentResolution
from app.core.errors import DocumentNotReadyError, InvalidRequestError
from app.db.models.document import Document
from app.db.models.message import Message
from app.db.models.source import SourceVersion

MAX_FILES = 8


async def checked_files(
    db: AsyncSession,
    partition_id: str,
    kb_ids: Collection[str],
    ids: list[str] | None,
) -> list[str]:
    if ids is None:
        return []
    if not ids or len(ids) > MAX_FILES or len(set(ids)) != len(ids) or not kb_ids:
        raise InvalidRequestError("请选择所选知识库中的 1 至 8 个文件。")
    ready = set(
        await db.scalars(
            select(Document.id).where(
                Document.partition_id == partition_id,
                Document.knowledge_base_id.in_(kb_ids),
                Document.id.in_(ids),
                Document.status == "ready",
                or_(Document.error_code.is_(None), Document.error_code != "DELETE_CLEANUP_FAILED"),
            )
        )
    )
    if ready != set(ids):
        # Same response for nonexistent, out-of-scope, removed and still-indexing IDs.
        raise DocumentNotReadyError("选择的文件当前不可读，请检查文件范围或索引状态。")
    return list(ids)


def resolve_selection(
    ids: list[str],
    documents: list[AvailableDocument],
) -> NamedDocumentResolution:
    names = {doc["document_id"]: doc["original_name"] for doc in documents}
    if not ids or not set(ids).issubset(names):
        raise DocumentNotReadyError("选定的资料已变更，请重新选择。")
    titles = [names[key] for key in ids]
    return {
        "status": "matched",
        "document_ids": ids,
        "document_names": titles,
        "protected_aliases": list(dict.fromkeys(name.casefold() for name in titles)),
    }


def same_scope(trace: dict | None, ids: Collection[str]) -> bool:
    return set((trace or {}).get("document_ids") or []) == set(ids)


def _dependencies(message: Message) -> Iterable[tuple[str, str, str]]:
    """Include evidence that was read but omitted or withdrawn from the answer."""
    trace = message.trace_json or {}
    for doc in trace.get("context_document_ids") or ():
        yield str(doc or ""), "", ""
    refs = list(message.citations_json or [])
    refs.extend((trace.get("document_evidence_snapshot") or {}).get("items") or [])
    for check in trace.get("fact_checks") or []:
        refs.extend(check.get("references") or [])
    for ref in refs:
        if ref.get("source_type") == "document" or ref.get("document_id"):
            yield (
                str(ref.get("document_id") or ""),
                str(ref.get("source_version_id") or ""),
                str(ref.get("parse_build_id") or ""),
            )


async def blocked_history(
    db: AsyncSession,
    partition_id: str,
    messages: Iterable[Message],
    kb_ids: Collection[str],
    selected: Collection[str],
) -> set[str]:
    """A cached answer cannot grant access beyond the current retrieval request.

    Check the whole turn, including references only present in the fact review.
    Do not remove a citation and reuse the prose derived from its contents.
    History display, in contrast, is governed by membership and source deletion.
    """
    from app.verification.sources import _version_query

    blocked = set()
    deps = {}
    for message in messages:
        trace = message.trace_json or {}
        if not same_scope(trace, selected) or not set(trace.get("context_kb_ids") or ()) <= set(
            kb_ids
        ):
            blocked.add(message.id)
        elif message.role == "assistant":
            deps[message.id] = set(_dependencies(message))
    documents = {doc for refs in deps.values() for doc, _, _ in refs if doc}
    if selected:
        documents.intersection_update(selected)
    ready = set()
    if kb_ids:
        for batch in batched(sorted(documents), 400):
            ready.update(
                await db.scalars(
                    select(Document.id).where(
                        Document.id.in_(batch),
                        Document.partition_id == partition_id,
                        Document.knowledge_base_id.in_(kb_ids),
                        Document.status == "ready",
                        or_(
                            Document.error_code.is_(None),
                            Document.error_code != "DELETE_CLEANUP_FAILED",
                        ),
                    )
                )
            )

    versions = {vid for refs in deps.values() for doc, vid, _ in refs if doc in ready and vid}
    pinned = {}
    for batch in batched(sorted(versions), 400):
        query = (
            _version_query(partition_id)
            .where(
                SourceVersion.id.in_(batch),
                SourceVersion.kind == "document",
            )
            .with_only_columns(
                SourceVersion.id,
                SourceVersion.document_id,
                SourceVersion.active_build_id,
            )
        )
        for vid, doc, build in await db.execute(query):
            pinned[vid] = (doc, build)
    for mid, refs in deps.items():
        for doc, vid, build in refs:
            current_doc, current_build = pinned.get(vid, (None, None))
            if (
                doc not in ready
                or (vid and current_doc != doc)
                or (build and current_build != build)
            ):
                blocked.add(mid)
                break
    return blocked
