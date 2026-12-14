"""Regression tests for the v1.1.1 durable background-job queue."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.base import Base, ensure_utc
from app.db.models.background_job import BackgroundJob
from app.jobs.queue import JobQueue, enqueue_job


@pytest.fixture
async def job_session_factory(tmp_path):
    database_path = tmp_path / "jobs.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database_path}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_enqueue_job_deduplicates_active_work(job_session_factory):
    async with job_session_factory() as db:
        first = await enqueue_job(
            db,
            job_type="document_ingest",
            target_id="doc-1",
            partition_id="partition-1",
        )
        second = await enqueue_job(
            db,
            job_type="document_ingest",
            target_id="doc-1",
            partition_id="partition-1",
        )
        await db.commit()

        count = await db.scalar(select(func.count(BackgroundJob.id)))

    assert first.id == second.id
    assert count == 1


@pytest.mark.asyncio
async def test_run_once_marks_successful_job_completed(job_session_factory):
    handled: list[str] = []

    async def handler(job: BackgroundJob) -> None:
        handled.append(job.target_id)

    async with job_session_factory() as db:
        job = await enqueue_job(
            db,
            job_type="document_ingest",
            target_id="doc-success",
            partition_id="partition-1",
        )
        job_id = job.id
        await db.commit()

    queue = JobQueue(
        session_factory=job_session_factory,
        handlers={"document_ingest": handler},
    )
    assert await queue.run_once() is True

    async with job_session_factory() as db:
        persisted = await db.get(BackgroundJob, job_id)

    assert handled == ["doc-success"]
    assert persisted is not None
    assert persisted.status == "completed"
    assert persisted.attempts == 1
    assert persisted.finished_at is not None


@pytest.mark.asyncio
async def test_failed_job_is_scheduled_with_exponential_retry(job_session_factory):
    async def handler(_job: BackgroundJob) -> None:
        raise ConnectionError("Qdrant is unavailable")

    async with job_session_factory() as db:
        job = await enqueue_job(
            db,
            job_type="document_delete",
            target_id="doc-retry",
            partition_id="partition-1",
            max_attempts=3,
        )
        job_id = job.id
        await db.commit()

    async with job_session_factory() as db:
        persisted_before_run = await db.get(BackgroundJob, job_id)
    assert persisted_before_run is not None
    now = ensure_utc(persisted_before_run.available_at)

    queue = JobQueue(
        session_factory=job_session_factory,
        handlers={"document_delete": handler},
        retry_base_seconds=2,
        retry_max_seconds=60,
    )
    assert await queue.run_once(now=now) is True

    async with job_session_factory() as db:
        persisted = await db.get(BackgroundJob, job_id)

    assert persisted is not None
    assert persisted.status == "retry_wait"
    assert persisted.attempts == 1
    assert ensure_utc(persisted.available_at) == now + timedelta(seconds=2)
    assert persisted.error_code == "ConnectionError"
    assert persisted.error_message == "Qdrant is unavailable"


@pytest.mark.asyncio
async def test_job_stops_retrying_after_max_attempts(job_session_factory):
    async def handler(_job: BackgroundJob) -> None:
        raise RuntimeError("permanent failure")

    async with job_session_factory() as db:
        job = await enqueue_job(
            db,
            job_type="document_delete",
            target_id="doc-failed",
            partition_id="partition-1",
            max_attempts=1,
        )
        job_id = job.id
        await db.commit()

    queue = JobQueue(
        session_factory=job_session_factory,
        handlers={"document_delete": handler},
    )
    assert await queue.run_once() is True

    async with job_session_factory() as db:
        persisted = await db.get(BackgroundJob, job_id)

    assert persisted is not None
    assert persisted.status == "failed"
    assert persisted.attempts == 1
    assert persisted.finished_at is not None


@pytest.mark.asyncio
async def test_stale_running_job_is_requeued_after_lease_expires(job_session_factory):
    now = datetime(2026, 7, 31, 12, 0, tzinfo=UTC)
    async with job_session_factory() as db:
        job = BackgroundJob(
            job_type="document_ingest",
            target_id="doc-stale",
            partition_id="partition-1",
            payload_json={},
            status="running",
            attempts=1,
            max_attempts=3,
            available_at=now - timedelta(minutes=10),
            locked_at=now - timedelta(minutes=6),
        )
        db.add(job)
        await db.commit()
        job_id = job.id

    queue = JobQueue(
        session_factory=job_session_factory,
        handlers={},
        lease_seconds=300,
    )
    recovered = await queue.recover_stale_jobs(now=now)

    async with job_session_factory() as db:
        persisted = await db.get(BackgroundJob, job_id)

    assert recovered == 1
    assert persisted is not None
    assert persisted.status == "queued"
    assert persisted.locked_at is None
    assert ensure_utc(persisted.available_at) == now
