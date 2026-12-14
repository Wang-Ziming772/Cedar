"""Materialize missing legacy locators only during an authorized document search."""

from __future__ import annotations

import logging
from collections.abc import Iterable

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.file_scope import MAX_FILES
from app.agent.state import RAGState
from app.db.models.document import Document
from app.db.models.source import SourceVersion
from app.embeddings.resources import GIB, check_windows_memory
from app.verification.access import require_member
from app.verification.contracts import VerificationNotFound
from app.verification.reading import original_parse_slot
from app.verification.sources import SourceNotFoundError, prepare_document_version

log = logging.getLogger(__name__)


def _missing(state: RAGState, ids: list[str]):
    return (
        select(Document.id)
        .outerjoin(SourceVersion, SourceVersion.id == Document.id)
        .where(
            Document.id.in_(ids),
            Document.partition_id == state["partition_id"],
            Document.knowledge_base_id.in_(state["knowledge_base_ids"]),
            Document.status == "ready",
            or_(Document.error_code.is_(None), Document.error_code != "DELETE_CLEANUP_FAILED"),
            SourceVersion.active_build_id.is_(None),
            SourceVersion.active_generation_id.is_(None),
            or_(SourceVersion.id.is_(None), SourceVersion.sha256 == Document.sha256),
        )
    )


async def prepare_for_reading(
    sessions: async_sessionmaker[AsyncSession],
    state: RAGState,
    documents: Iterable[str | None],
) -> None:
    """Backfill a missing text parse, never a vector generation or an existing build.

    No writes on history, permission checks, source GETs, receipt replay or an
    empty search. Viewer-only accounts can still use previously prepared spans.
    """
    if (
        state.get("retry_from_run_id")
        or not state.get("partition_id")
        or not state.get("knowledge_base_ids")
        or not state.get("user_id")
    ):
        return
    requested = set(state.get("selected_document_ids") or state.get("target_document_ids") or [])
    ids = list(
        dict.fromkeys(doc for doc in documents if doc and (not requested or doc in requested))
    )
    if not ids or len(ids) > MAX_FILES:
        return
    partition, user = state["partition_id"], state["user_id"]
    async with sessions() as db:
        missing = set(await db.scalars(_missing(state, ids)))
    if not missing:
        return
    async with original_parse_slot:
        for key in ids:
            if key not in missing:
                continue
            async with sessions() as db:
                try:
                    if await require_member(db, partition, user) not in {"owner", "editor"}:
                        return
                    if not await db.scalar(_missing(state, [key])):
                        continue
                    # The normal ingestion path already limits file sizes. Check
                    # headroom before opening even the first original on Windows.
                    check_windows_memory(4 * GIB)
                    version = await prepare_document_version(db, partition, key)
                    if (
                        version.document_id != key
                        or not version.active_build_id
                        or version.status == "failed"
                        or version.knowledge_base_id not in state["knowledge_base_ids"]
                    ):
                        continue
                    await require_member(db, partition, user, write=True)
                    await db.commit()
                except (SourceNotFoundError, VerificationNotFound):
                    continue
                except Exception as exc:
                    # Keep FTS/vector evidence usable. The citation will explicitly
                    # identify an unavailable original instead of inventing a span.
                    log.warning("Document locators unavailable (%s)", type(exc).__name__)
