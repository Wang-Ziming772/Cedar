"""Legacy file lookup materializes text spans on demand without triggering indexing."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.agent import reading_cache
from app.agent.document_reading import pin_chunks
from app.agent.nodes import make_retrieve_documents_node
from app.core.config import settings
from app.db.models import (
    Document,
    EvidenceSpan,
    KnowledgeBase,
    Partition,
    PartitionMember,
    SourceIndexGeneration,
    SourceVersion,
    User,
)
from app.verification.sources import digest, register_document

SOURCE = "Reranking reorders all passages."
BODY = "# 2 Results\n\n" + SOURCE
STATE = {
    "partition_id": "p",
    "user_id": "user",
    "knowledge_base_ids": ["kb"],
    "target_document_ids": ["one"],
    "selected_document_ids": ["one"],
    "source_lock": "named_document",
    "original_question": "第 2 节讲了什么？",
    "standalone_question": "第 2 节讲了什么？",
    "document_queries": ["第 2 节"],
}


@pytest.fixture
async def legacy(test_db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    db = test_db
    db.add(User(id="user", username="user", display_name="Reader", password_hash="test"))
    db.add(Partition(id="p", created_by="user", name="P", slug="p"))
    db.add(PartitionMember(partition_id="p", user_id="user", role="editor"))
    db.add(
        KnowledgeBase(
            id="kb",
            partition_id="p",
            name="chosen",
            created_by="user",
            embedding_model="fake",
            embedding_dimension=4,
        )
    )
    for name in ("one", "two"):
        data = (BODY if name == "one" else "# Other\n\nOther file").encode()
        relative = f"p/kb/{name}/report.md"
        path = Path(settings.files_path, relative)
        path.parent.mkdir(parents=True)
        path.write_bytes(data)
        db.add(
            Document(
                id=name,
                partition_id="p",
                knowledge_base_id="kb",
                uploaded_by="user",
                original_name="report.md",
                stored_path=relative,
                mime_type="text/plain",
                size_bytes=len(data),
                sha256=digest(data),
                status="ready",
            )
        )
    await db.commit()
    return async_sessionmaker(db.bind, expire_on_commit=False)


async def test_legacy_structure_is_prepared_once_for_first_search_only(legacy, monkeypatch):
    tracked = AsyncMock(wraps=reading_cache.prepare_document_version)
    monkeypatch.setattr(reading_cache, "prepare_document_version", tracked)
    retriever = AsyncMock()
    search = make_retrieve_documents_node(retriever, legacy)
    result = await search(dict(STATE))
    assert any(e["content"] == SOURCE for e in result["document_evidence"])
    retriever.retrieve.assert_not_awaited()
    await reading_cache.prepare_for_reading(legacy, STATE, ["one", "two"])
    tracked.assert_awaited_once()
    async with legacy() as db:
        assert not await db.get(SourceVersion, "two")
        version = await db.get(SourceVersion, "one")
        assert version.original_path and not version.active_generation_id
        assert await db.scalar(select(func.count()).select_from(SourceIndexGeneration)) == 0
        item = {"document_id": "one", "content": SOURCE, "content_sha256": digest(SOURCE)}
        await pin_chunks(db, STATE, [item])
        recovered = await db.get(EvidenceSpan, item["span_id"])
        assert item["parse_build_id"] == version.active_build_id
        assert recovered.text == SOURCE


@pytest.mark.parametrize(
    "change",
    [
        {"user_id": "missing"},
        {"partition_id": "other"},
        {"knowledge_base_ids": ["other"]},
        {"selected_document_ids": ["two"]},
        {"retry_from_run_id": "old"},
    ],
)
async def test_out_of_scope_search_never_materializes_a_source(legacy, change):
    await reading_cache.prepare_for_reading(legacy, {**STATE, **change}, ["one"])
    async with legacy() as db:
        assert not await db.get(SourceVersion, "one")


@pytest.mark.parametrize("bad", ["viewer", "missing", "changed", "deleted", "low_ram"])
async def test_missing_source_and_limited_roles_never_publish_false_anchors(
    legacy, bad, monkeypatch
):
    async with legacy() as db:
        doc = await db.get(Document, "one")
        await register_document(db, doc)
        path = Path(settings.files_path, doc.stored_path)
        if bad == "viewer":
            member = await db.scalar(select(PartitionMember))
            member.role = "viewer"
        elif bad == "deleted":
            doc.status = "deleting"
        elif bad == "low_ram":

            def fail(_):
                raise RuntimeError("low memory")

            monkeypatch.setattr(reading_cache, "check_windows_memory", fail)
        else:
            # Move only this temporary fixture, preserving the original for recovery.
            path.rename(path.with_suffix(".bak"))
            if bad == "changed":
                path.write_text("different", encoding="utf-8")
        await db.commit()
    await reading_cache.prepare_for_reading(legacy, STATE, ["one"])
    async with legacy() as db:
        version = await db.get(SourceVersion, "one")
        assert version.active_build_id is None and version.status == "pending"
        item = {"document_id": "one", "content": SOURCE, "content_sha256": digest(SOURCE)}
        await pin_chunks(db, STATE, [item])
        assert not item.get("span_id")
        assert item["reading_coverage"]["issues"] == ["INDEX_TEXT_ONLY"]
