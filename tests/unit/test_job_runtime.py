"""Runtime integration tests for durable document jobs."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.base import Base
from app.db.models.background_job import BackgroundJob
from app.db.models.document import Document
from app.db.models.knowledge_base import KnowledgeBase
from app.jobs.runtime import enqueue_recovery_jobs


@pytest.fixture
async def runtime_session_factory(tmp_path):
    database_path = tmp_path / "runtime.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database_path}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_recovery_enqueues_only_unfinished_document_work(runtime_session_factory):
    async with runtime_session_factory() as db:
        db.add(
            KnowledgeBase(
                id="kb-recovery",
                partition_id="partition-1",
                name="Recovery",
                embedding_model="BAAI/bge-m3",
                embedding_dimension=1024,
                created_by="user-1",
            )
        )
        for document_id, status in (
            ("doc-pending", "pending"),
            ("doc-indexing", "indexing"),
            ("doc-deleting", "deleting"),
            ("doc-ready", "ready"),
        ):
            db.add(
                Document(
                    id=document_id,
                    partition_id="partition-1",
                    knowledge_base_id="kb-recovery",
                    uploaded_by="user-1",
                    original_name=f"{document_id}.txt",
                    stored_path=f"partition-1/kb-recovery/{document_id}.txt",
                    mime_type="text/plain",
                    size_bytes=1,
                    sha256=document_id.ljust(64, "0"),
                    status=status,
                )
            )
        await db.commit()

    assert await enqueue_recovery_jobs(runtime_session_factory) == 3
    assert await enqueue_recovery_jobs(runtime_session_factory) == 0

    async with runtime_session_factory() as db:
        jobs = (
            await db.execute(select(BackgroundJob).order_by(BackgroundJob.target_id))
        ).scalars().all()
        job_count = await db.scalar(select(func.count(BackgroundJob.id)))

    assert job_count == 3
    assert [(job.target_id, job.job_type) for job in jobs] == [
        ("doc-deleting", "document_delete"),
        ("doc-indexing", "document_ingest"),
        ("doc-pending", "document_ingest"),
    ]


@pytest.mark.asyncio
async def test_final_delete_failure_is_visible_on_document(
    monkeypatch,
    runtime_session_factory,
) -> None:
    from app.ingestion.service import IngestionService
    from app.jobs import runtime

    async with runtime_session_factory() as db:
        db.add(
            KnowledgeBase(
                id="kb-delete-failure",
                partition_id="partition-1",
                name="Delete failure",
                embedding_model="BAAI/bge-m3",
                embedding_dimension=1024,
                created_by="user-1",
            )
        )
        db.add(
            Document(
                id="doc-delete-failure",
                partition_id="partition-1",
                knowledge_base_id="kb-delete-failure",
                uploaded_by="user-1",
                original_name="failed.txt",
                stored_path="partition-1/kb-delete-failure/failed.txt",
                mime_type="text/plain",
                size_bytes=1,
                sha256="f" * 64,
                status="deleting",
            )
        )
        await db.commit()

    async def fail_delete(_document_id: str) -> None:
        raise ConnectionError("Qdrant unavailable")

    monkeypatch.setattr(IngestionService, "delete_document", fail_delete)
    monkeypatch.setattr(runtime, "async_session", runtime_session_factory)
    job = BackgroundJob(
        job_type="document_delete",
        target_id="doc-delete-failure",
        partition_id="partition-1",
        payload_json={},
        status="running",
        attempts=3,
        max_attempts=3,
    )

    with pytest.raises(ConnectionError, match="Qdrant unavailable"):
        await runtime._handle_delete(job)

    async with runtime_session_factory() as db:
        document = await db.get(Document, "doc-delete-failure")

    assert document is not None
    assert document.status == "failed"
    assert document.error_code == "DELETE_CLEANUP_FAILED"
