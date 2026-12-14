"""Create missing document locators only when a user asks to read that version."""

from __future__ import annotations

import asyncio
import copy
from typing import TYPE_CHECKING

from sqlalchemy import select

from app.db.models.document import Document
from app.embeddings.resources import GIB, check_windows_memory
from app.verification.sources import comparison_build, prepare_document_version, resolve_version

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.db.models.source import SourceVersion
    from app.verification.runtime import VerificationContext

# Chat and both research modes share a slot for legacy original extraction.
original_parse_slot = asyncio.Lock()


async def pending_originals(
    db: AsyncSession,
    partition: str,
    versions: Sequence[SourceVersion],
) -> set[str]:
    """Identify readable legacy files without opening any original or model."""
    todo = {
        version.id: version.document_id
        for version in versions
        if version.document_id
        and version.status == "pending"
        and not version.active_build_id
        and not version.active_generation_id
    }
    if not todo:
        return set()
    ready = set(
        await db.scalars(
            select(Document.id).where(
                Document.partition_id == partition,
                Document.id.in_(list(todo.values())),
                Document.status == "ready",
            )
        )
    )
    return {key for key, doc in todo.items() if doc in ready}


async def pin_readable_build(
    ctx: VerificationContext,
    vid: str,
    *,
    layout: bool = False,
) -> str | None:
    """Pin newly extracted spans under the same lease. Never rebind an existing revision."""
    pinned = ctx.inputs["source_builds"].get(vid)
    if pinned and (not layout or ctx.parent_report):
        return None
    async with original_parse_slot:
        await ctx.authorize([vid])
        async with ctx.session_factory() as db:
            source = await resolve_version(db, ctx.partition_id, vid, user_id=ctx.user_id)
            if (
                not pinned
                and not source.active_build_id
                and not await pending_originals(
                    db,
                    ctx.partition_id,
                    [source],
                )
            ):
                return None
            try:
                check_windows_memory(4 * GIB)
            except RuntimeError:
                return "可用内存或系统提交余量不足，未补充解析原件。"
            if pinned:
                build = await comparison_build(db, source, pinned)
            else:
                # A concurrent explicit ingestion may have completed while queued.
                if not source.active_build_id:
                    source = await prepare_document_version(db, ctx.partition_id, vid)
                build = source.active_build_id
            if not build or build == pinned:
                return None
            run = await ctx._lease(db)
            await ctx._authorize(db, [vid], None, None)
            run.inputs = {
                **run.inputs,
                "source_builds": {**run.inputs["source_builds"], vid: build},
                "source_generations": {**run.inputs["source_generations"], vid: None},
            }
            inputs = copy.deepcopy(run.inputs)
            await db.commit()
            ctx.inputs = inputs
            return None
