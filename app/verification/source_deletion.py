"""Withdraw old conversational evidence before asynchronous source cleanup."""

from __future__ import annotations

import asyncio
import shutil
from collections import defaultdict
from datetime import datetime

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.base import ensure_utc, utcnow
from app.db.models.agent_run import AgentRun
from app.db.models.document import Document
from app.db.models.message import Message
from app.db.models.partition import Partition
from app.db.models.source import Source, SourceVersion
from app.db.models.verification import (
    ArtifactRevision,
    VerificationArtifact,
    VerificationRun,
    VerificationStep,
)
from app.db.models.web_search_cache import WebSearchCache
from app.db.session import async_session

_WITHDRAWN = "此回答引用的资料已撤回，相关正文和出处已隐藏。"


def _refers_to(value: object, document_id: str, source_name: str) -> bool:
    if isinstance(value, dict):
        if value.get("document_id") == document_id:
            return True
        if not value.get("document_id") and any(
            isinstance(value.get(key), str) and value[key].casefold() == source_name
            for key in ("source_name", "filename", "original_name")
        ):
            return True
        return any(_refers_to(item, document_id, source_name) for item in value.values())
    if isinstance(value, list):
        return any(_refers_to(item, document_id, source_name) for item in value)
    return value == document_id


async def redact_document_history(db: AsyncSession, document: Document) -> list[str]:
    """Hide links, derived assistant answers, and traces in the withdrawal transaction."""
    message_rows = list(
        await db.scalars(
            select(Message).where(
                Message.partition_id == document.partition_id,
                Message.role == "assistant",
            )
        )
    )
    runs = list(
        await db.scalars(
            select(AgentRun).where(
                AgentRun.partition_id == document.partition_id,
            )
        )
    )
    affected: dict[str, datetime] = {}
    runs_by_conversation: dict[str, list[AgentRun]] = defaultdict(list)
    messages_by_id = {row.id: row for row in message_rows}
    source_name = document.original_name.casefold()

    def record(conversation_id: str, created_at: datetime) -> None:
        created_at = ensure_utc(created_at)
        affected[conversation_id] = min(affected.get(conversation_id, created_at), created_at)

    for message in message_rows:
        if _refers_to(
            [message.citations_json, message.trace_json],
            document.id,
            source_name,
        ):
            record(message.conversation_id, message.created_at)

    for run in runs:
        runs_by_conversation[run.conversation_id].append(run)
        assistant = messages_by_id.get(run.assistant_message_id or "")
        if _refers_to(run.trace_json, document.id, source_name) or (
            document.knowledge_base_id in (run.knowledge_base_ids_json or [])
            and (
                run.status in {"queued", "running"}
                or (assistant is not None and not assistant.citations_json)
            )
        ):
            record(run.conversation_id, run.created_at)

    threads = set()
    for message in message_rows:
        threshold = affected.get(message.conversation_id)
        if threshold is not None and ensure_utc(message.created_at) >= threshold:
            message.content = _WITHDRAWN
            message.reasoning_content = None
            message.citations_json = []
            message.trace_json = None

    for conversation_id, conversation_runs in runs_by_conversation.items():
        threshold = affected.get(conversation_id)
        for run in conversation_runs:
            # A checkpoint may contain retrieved candidates the final response did not cite.
            selected_kb = document.knowledge_base_id in (run.knowledge_base_ids_json or [])
            affected_run = threshold is not None and ensure_utc(run.created_at) >= threshold
            if selected_kb or affected_run:
                threads.add(f"{document.partition_id}:{run.conversation_id}:{run.id}")
                run.trace_json = None
                # Reasoning can mention a retrieved excerpt the final answer did not cite.
                assistant = messages_by_id.get(run.assistant_message_id or "")
                if assistant:
                    assistant.reasoning_content = None
            if affected_run and run.status in {"queued", "running"}:
                run.status = "cancelled"
                run.error_code = "SOURCE_DELETED"
                run.finished_at = utcnow()
    return sorted(threads)


async def purge_checkpoints(thread_ids: list[str]) -> None:
    """Purge checkpoint threads idempotently, leaving failures for the durable retry."""
    path = settings.data_path / "checkpoints" / "agent_checkpoints.db"
    if not thread_ids or not path.is_file():
        return
    async with AsyncSqliteSaver.from_conn_string(str(path)) as store:
        for thread_id in thread_ids:
            await store.adelete_thread(thread_id)


async def redact_verification_history(
    db: AsyncSession,
    partition_id: str,
    *,
    document_id: str | None = None,
    kb_id: str | None = None,
) -> None:
    """Remove derived excerpts while retaining references that enforce withdrawal."""
    statement = select(SourceVersion.id).where(SourceVersion.partition_id == partition_id)
    if document_id is not None:
        statement = statement.where(SourceVersion.document_id == document_id)
    if kb_id is not None:
        statement = statement.where(SourceVersion.knowledge_base_id == kb_id)
    source_ids = set(await db.scalars(statement))
    if not source_ids:
        return

    revision_keys = (
        await db.execute(
            select(
                ArtifactRevision.artifact_id,
                ArtifactRevision.revision,
                ArtifactRevision.run_id,
                ArtifactRevision.source_version_ids,
            )
            .join(VerificationArtifact, VerificationArtifact.id == ArtifactRevision.artifact_id)
            .where(VerificationArtifact.partition_id == partition_id)
        )
    ).all()
    affected_runs = set()
    for artifact_id, revision, run_id, version_ids in revision_keys:
        if source_ids.intersection(version_ids):
            await db.execute(
                update(ArtifactRevision)
                .where(
                    ArtifactRevision.artifact_id == artifact_id,
                    ArtifactRevision.revision == revision,
                )
                .values(report={"title": "", "rows": []})
            )
            affected_runs.add(run_id)

    candidates = (
        await db.execute(
            select(
                VerificationRun.id,
                VerificationRun.inputs["old_source_version_id"].as_string(),
                VerificationRun.inputs["new_source_version_id"].as_string(),
                VerificationRun.inputs["paper_source_version_ids"],
            ).where(VerificationRun.partition_id == partition_id)
        )
    ).all()
    affected_runs.update(
        run_id for run_id, old, new, papers in candidates
        if old in source_ids or new in source_ids or source_ids.intersection(papers or [])
    )
    if affected_runs:
        await db.execute(
            update(VerificationStep)
            .where(VerificationStep.run_id.in_(affected_runs))
            .values(result=None)
        )
        await db.execute(
            update(VerificationRun)
            .where(
                VerificationRun.id.in_(affected_runs),
                VerificationRun.status.in_(("queued", "running")),
            )
            .values(
                status="cancelled",
                lease_expires_at=None,
                stop_reason="source_deleted",
                error_code="SOURCE_DELETED",
                finished_at=utcnow(),
            )
        )


async def delete_empty_sources(db: AsyncSession, partition_id: str, *, kb_id: str) -> None:
    await db.execute(
        delete(Source).where(
            Source.partition_id == partition_id,
            Source.knowledge_base_id == kb_id,
            ~select(SourceVersion.id).where(SourceVersion.source_id == Source.id).exists(),
        )
    )


async def delete_partition_storage(partition_id: str) -> None:
    """Retryable purge after the partition has stopped authorizing reads and writes."""
    from app.ingestion.indexer import Indexer
    from app.retrieval.verification import delete_partition_points

    async with async_session() as db:
        partition = await db.get(Partition, partition_id)
        if partition is None or partition.status != "deleting":
            return
        runs = (
            await db.execute(
                select(AgentRun.conversation_id, AgentRun.id).where(
                    AgentRun.partition_id == partition_id
                )
            )
        ).all()
        await purge_checkpoints(
            [f"{partition_id}:{conversation_id}:{run_id}" for conversation_id, run_id in runs]
        )
        indexer = Indexer()
        try:
            await indexer.delete_partition_points(partition_id)
        finally:
            await indexer.close()
        await delete_partition_points(partition_id)
        root = settings.files_path.resolve()
        partition_dir = (root / partition_id).resolve()
        if partition_dir != root / partition_id or partition_dir.parent != root:
            raise ValueError("Invalid partition storage directory.")
        if partition_dir.exists():
            await asyncio.to_thread(shutil.rmtree, partition_dir)
        await db.execute(delete(WebSearchCache).where(WebSearchCache.partition_id == partition_id))
        # Legacy run records have restrictive foreign keys to their conversation messages.
        await db.execute(delete(AgentRun).where(AgentRun.partition_id == partition_id))
        await db.execute(
            delete(Partition).where(
                Partition.id == partition_id,
                Partition.status == "deleting",
            )
        )
        await db.commit()
