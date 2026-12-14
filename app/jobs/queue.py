"""SQLite-backed queue primitives."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.db.base import utcnow
from app.db.models.background_job import BackgroundJob

JobHandler = Callable[[BackgroundJob], Awaitable[None]]


async def enqueue_job(
    db: AsyncSession,
    *,
    job_type: str,
    target_id: str,
    partition_id: str | None,
    payload: dict | None = None,
    max_attempts: int | None = None,
) -> BackgroundJob:
    """Insert one durable job unless equivalent active work already exists."""
    active_statuses = ("queued", "running", "retry_wait")
    existing = await db.scalar(
        select(BackgroundJob)
        .where(
            BackgroundJob.job_type == job_type,
            BackgroundJob.target_id == target_id,
            BackgroundJob.status.in_(active_statuses),
        )
        .order_by(BackgroundJob.created_at.asc())
        .limit(1)
    )
    if existing is not None:
        return existing

    job = BackgroundJob(
        job_type=job_type,
        target_id=target_id,
        partition_id=partition_id,
        payload_json=dict(payload or {}),
        status="queued",
        attempts=0,
        max_attempts=max_attempts or settings.job_max_attempts,
        available_at=utcnow(),
    )
    db.add(job)
    await db.flush()
    return job


class JobQueue:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        handlers: dict[str, JobHandler],
        retry_base_seconds: float | None = None,
        retry_max_seconds: float | None = None,
        lease_seconds: float | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._handlers = handlers
        self._retry_base_seconds = (
            retry_base_seconds
            if retry_base_seconds is not None
            else settings.job_retry_base_seconds
        )
        self._retry_max_seconds = (
            retry_max_seconds
            if retry_max_seconds is not None
            else settings.job_retry_max_seconds
        )
        self._lease_seconds = (
            lease_seconds if lease_seconds is not None else settings.job_lease_seconds
        )

    async def run_once(self, *, now: datetime | None = None) -> bool:
        """Claim and execute one due job; return whether work was found."""
        current_time = now or datetime.now(UTC)
        async with self._session_factory() as db:
            job = await db.scalar(
                select(BackgroundJob)
                .where(
                    BackgroundJob.status.in_(("queued", "retry_wait")),
                    BackgroundJob.available_at <= current_time,
                )
                .order_by(BackgroundJob.available_at.asc(), BackgroundJob.created_at.asc())
                .limit(1)
            )
            if job is None:
                return False

            job.status = "running"
            job.attempts += 1
            job.locked_at = current_time
            job.finished_at = None
            job.error_code = None
            job.error_message = None
            await db.commit()

        try:
            handler = self._handlers.get(job.job_type)
            if handler is None:
                raise RuntimeError(f"No handler registered for job type '{job.job_type}'")
            await handler(job)
        except Exception as exc:
            await self._record_failure(job.id, current_time, exc)
        else:
            async with self._session_factory() as db:
                persisted = await db.get(BackgroundJob, job.id)
                if persisted is not None and persisted.status == "running":
                    persisted.status = "completed"
                    persisted.locked_at = None
                    persisted.finished_at = current_time
                    await db.commit()
        return True

    async def recover_stale_jobs(self, *, now: datetime | None = None) -> int:
        """Requeue running jobs whose worker lease has expired."""
        current_time = now or datetime.now(UTC)
        cutoff = current_time - timedelta(seconds=self._lease_seconds)
        async with self._session_factory() as db:
            result = await db.execute(
                update(BackgroundJob)
                .where(
                    BackgroundJob.status == "running",
                    BackgroundJob.locked_at.is_not(None),
                    BackgroundJob.locked_at <= cutoff,
                )
                .values(
                    status="queued",
                    locked_at=None,
                    available_at=current_time,
                    error_code="STALE_LEASE_RECOVERED",
                    error_message="The previous worker stopped before completing this job.",
                )
            )
            await db.commit()
            return int(getattr(result, "rowcount", 0) or 0)

    async def _record_failure(
        self,
        job_id: str,
        current_time: datetime,
        exc: Exception,
    ) -> None:
        async with self._session_factory() as db:
            persisted = await db.get(BackgroundJob, job_id)
            if persisted is None:
                return

            persisted.locked_at = None
            persisted.error_code = type(exc).__name__[:100]
            message = str(exc).strip() or type(exc).__name__
            persisted.error_message = message[:500]
            if persisted.attempts >= persisted.max_attempts:
                persisted.status = "failed"
                persisted.finished_at = current_time
            else:
                delay = min(
                    self._retry_max_seconds,
                    self._retry_base_seconds * (2 ** max(0, persisted.attempts - 1)),
                )
                persisted.status = "retry_wait"
                persisted.available_at = current_time + timedelta(seconds=delay)
                persisted.finished_at = None
            await db.commit()
