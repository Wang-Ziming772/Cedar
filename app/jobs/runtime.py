"""In-process worker for SQLite-backed document jobs."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.db.models.background_job import BackgroundJob
from app.db.models.document import Document
from app.db.models.partition import Partition
from app.db.session import async_session
from app.jobs.queue import JobQueue, enqueue_job

logger = logging.getLogger(__name__)

_worker_task: asyncio.Task[None] | None = None
_stop_event: asyncio.Event | None = None
_wake_event: asyncio.Event | None = None
_queue: JobQueue | None = None


async def enqueue_recovery_jobs(
    session_factory: async_sessionmaker[AsyncSession] = async_session,
) -> int:
    """Create missing durable jobs for documents left unfinished."""
    async with session_factory() as db:
        before = int(await db.scalar(select(func.count(BackgroundJob.id))) or 0)
        documents = (
            await db.execute(
                select(Document).where(
                    Document.status.in_(("pending", "indexing", "deleting"))
                )
            )
        ).scalars().all()
        for document in documents:
            deleting = document.status == "deleting"
            await enqueue_job(
                db,
                job_type="document_delete" if deleting else "document_ingest",
                target_id=document.id,
                partition_id=document.partition_id,
                payload={"knowledge_base_id": document.knowledge_base_id},
            )
        deleting_partitions = await db.scalars(
            select(Partition.id).where(Partition.status == "deleting")
        )
        for partition_id in deleting_partitions:
            await enqueue_job(
                db, job_type="partition_delete", target_id=partition_id,
                partition_id=partition_id,
            )
        # Upload, attachment and reindex enqueue their own source jobs in the
        # corresponding write transaction. Opening a legacy database is not a
        # request to embed every source that lacks an active parse.
        await db.commit()
        after = int(await db.scalar(select(func.count(BackgroundJob.id))) or 0)
    return after - before


async def _handle_ingest(job: BackgroundJob) -> None:
    from app.ingestion.service import IngestionService

    await IngestionService.ingest_document(job.target_id)


async def _handle_reindex(job: BackgroundJob) -> None:
    from app.ingestion.service import IngestionService

    await IngestionService.reindex_document(job.target_id)


async def _handle_delete(job: BackgroundJob) -> None:
    from app.ingestion.service import IngestionService
    from app.verification.source_deletion import purge_checkpoints

    try:
        await purge_checkpoints(job.payload_json.get("checkpoint_threads", []))
        await IngestionService.delete_document(job.target_id)
    except Exception as exc:
        if job.attempts >= job.max_attempts:
            await _mark_delete_failed(job.target_id, exc)
        raise


async def _handle_source_index(job: BackgroundJob) -> None:
    from app.retrieval.verification import build_generation
    from app.verification.sources import SourceNotFoundError

    if job.partition_id is None:
        return
    async with async_session() as db:
        try:
            await build_generation(
                db, job.partition_id, job.target_id,
                rebuild=bool(job.payload_json.get("rebuild")),
            )
        except SourceNotFoundError:
            return


async def _handle_partition_delete(job: BackgroundJob) -> None:
    from app.verification.source_deletion import delete_partition_storage

    await delete_partition_storage(job.target_id)


async def _mark_delete_failed(document_id: str, exc: Exception) -> None:
    async with async_session() as db:
        document = await db.get(Document, document_id)
        if document is None:
            return
        document.status = "failed"
        document.error_code = "DELETE_CLEANUP_FAILED"
        document.error_message = (str(exc).strip() or type(exc).__name__)[:500]
        await db.commit()


async def start_job_runtime() -> None:
    """Recover unfinished work and start the single local worker."""
    global _queue, _stop_event, _wake_event, _worker_task

    if _worker_task is not None and not _worker_task.done():
        return

    _stop_event = asyncio.Event()
    _wake_event = asyncio.Event()
    _queue = JobQueue(
        session_factory=async_session,
        handlers={
            "document_ingest": _handle_ingest,
            "document_reindex": _handle_reindex,
            "document_delete": _handle_delete,
            "source_index": _handle_source_index,
            "partition_delete": _handle_partition_delete,
        },
    )
    stale_count = await _queue.recover_stale_jobs()
    recovered_count = await enqueue_recovery_jobs()
    if stale_count or recovered_count:
        logger.info(
            "document_jobs_recovered stale=%s enqueued=%s",
            stale_count,
            recovered_count,
        )
    _worker_task = asyncio.create_task(
        _worker_loop(_queue, _stop_event, _wake_event),
        name="document-job-worker",
    )


async def stop_job_runtime() -> None:
    """Stop the local worker after its current job completes."""
    global _queue, _stop_event, _wake_event, _worker_task

    task = _worker_task
    if task is None:
        return
    if _stop_event is not None:
        _stop_event.set()
    if _wake_event is not None:
        _wake_event.set()
    await task
    _worker_task = None
    _stop_event = None
    _wake_event = None
    _queue = None


def notify_job_worker() -> None:
    """Wake the worker after a request commits new work."""
    if _wake_event is not None:
        _wake_event.set()


def job_runtime_status() -> str:
    """Return a compact health status for the readiness endpoint."""
    if _worker_task is None or _worker_task.done():
        return "stopped"
    return "ok"


async def _worker_loop(
    queue: JobQueue,
    stop_event: asyncio.Event,
    wake_event: asyncio.Event,
) -> None:
    while not stop_event.is_set():
        try:
            while not stop_event.is_set() and await queue.run_once():
                pass
        except Exception:
            logger.exception("document_job_worker_iteration_failed")

        if stop_event.is_set():
            break
        wake_event.clear()
        with suppress(TimeoutError):
            await asyncio.wait_for(
                wake_event.wait(),
                timeout=settings.job_poll_interval_seconds,
            )
