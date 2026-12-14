"""Frozen sources, version-scoped retrieval, and withdrawal regressions."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import pymupdf
import pytest
from fastapi import BackgroundTasks, FastAPI
from httpx import ASGITransport, AsyncClient
from qdrant_client import AsyncQdrantClient
from sqlalchemy import select

from app.api.deps import CurrentUser, PartitionScope, get_current_user
from app.api.error_handlers import register_error_handlers
from app.api.v1.sources import router as sources_router
from app.core.config import settings
from app.db.models.agent_run import AgentRun
from app.db.models.conversation import Conversation
from app.db.models.document import Document
from app.db.models.knowledge_base import KnowledgeBase
from app.db.models.message import Message
from app.db.models.partition import Partition
from app.db.models.partition_member import PartitionMember
from app.db.models.source import SourceIndexGeneration
from app.db.models.user import User
from app.db.session import get_db
from app.ingestion.source_parser import parse_document
from app.retrieval import verification
from app.services.document import DocumentService
from app.verification import sources
from app.verification.source_deletion import redact_document_history
from app.verification.sources import (
    SourceNotFoundError,
    attach_document_version,
    digest,
    get_span,
    list_spans,
    list_versions,
    map_legacy_chunk,
    prepare_document_version,
    read_original,
    register_document,
    store_web_snapshot,
)
from app.web_search.base import FetchedPage


async def _new_document(db, name, body, *, document_id="doc-1", partition_id="partition-1"):
    kb_id = f"kb-{partition_id}"
    if await db.get(Partition, partition_id) is None:
        db.add(
            Partition(
                id=partition_id,
                name=partition_id,
                slug=partition_id,
                created_by="user-1",
            )
        )
        db.add(
            KnowledgeBase(
                id=kb_id,
                partition_id=partition_id,
                name=kb_id,
                created_by="user-1",
                embedding_model="model",
                embedding_dimension=1024,
            )
        )
        await db.flush()
    relative_path = f"{partition_id}/{kb_id}/{document_id}/{name}"
    path = Path(settings.files_path, relative_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    doc = Document(
        id=document_id,
        partition_id=partition_id,
        knowledge_base_id=kb_id,
        uploaded_by="user-1",
        original_name=name,
        stored_path=relative_path,
        mime_type="text/plain",
        size_bytes=len(body),
        sha256=digest(body),
        status="ready",
    )
    db.add(doc)
    await db.flush()
    await register_document(db, doc)
    return doc, path


async def test_same_text_different_location_and_frozen_original(test_db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    content = "# 章节一\n\nsame contents\n\n# Section B\n\nsame contents\n".encode()
    doc, path = await _new_document(test_db, "guide.md", content)
    version = await prepare_document_version(test_db, doc.partition_id, doc.id)
    await test_db.commit()
    path.write_bytes(b"changed legacy file")
    repeated = [
        span
        for span in await list_spans(test_db, doc.partition_id, version.id)
        if span.text == "same contents"
    ]
    assert len(repeated) == 2
    assert repeated[0].id != repeated[1].id
    assert repeated[0].sha256 == repeated[1].sha256
    assert [span.section for span in repeated] == ["章节一", "Section B"]
    text = content.decode()
    for span in repeated:
        assert text[span.locator["start"] : span.locator["end"]] == span.text
    assert await read_original(version) == content
    with pytest.raises(SourceNotFoundError):
        await get_span(test_db, "another-partition", repeated[0].id)
    assert (
        await map_legacy_chunk(
            test_db,
            doc.partition_id,
            doc.id,
            content="same contents",
            fingerprint=digest("same contents"),
            page=None,
        )
        is None
    )
    heading = await map_legacy_chunk(
        test_db,
        doc.partition_id,
        doc.id,
        content="# Section B",
        fingerprint=digest("# Section B"),
        page=None,
    )
    assert heading is not None and heading.section == "Section B"
    assert (
        await map_legacy_chunk(
            test_db,
            doc.partition_id,
            doc.id,
            content="# Section B",
            fingerprint=digest("different bytes"),
            page=None,
        )
        is None
    )

    doc.status = "deleting"
    await test_db.flush()
    assert await list_versions(test_db, doc.partition_id) == []
    with pytest.raises(SourceNotFoundError):
        await get_span(test_db, doc.partition_id, repeated[0].id)


async def test_legacy_original_changed_and_recovered(test_db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    content = b"Recover this version"
    doc, path = await _new_document(test_db, "guide.txt", content)
    path.write_bytes(b"corruption")
    version = await prepare_document_version(test_db, doc.partition_id, doc.id)
    assert version.status == "failed"
    assert version.coverage["issues"] == ["ORIGINAL_MISSING_OR_CHANGED"]
    assert version.active_build_id is None
    path.write_bytes(content)
    version = await prepare_document_version(test_db, doc.partition_id, doc.id)
    assert version.status == "ready"
    assert (await list_spans(test_db, doc.partition_id, version.id))[0].text == content.decode()


async def test_attach_is_explicit_and_does_not_replace_the_document_version(
    test_db,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    old_doc, _ = await _new_document(test_db, "same-name.txt", b"old")
    new_doc, _ = await _new_document(test_db, "same-name.txt", b"new", document_id="doc-2")
    alien, _ = await _new_document(
        test_db,
        "same-name.txt",
        b"unknown",
        document_id="doc-3",
        partition_id="alien",
    )
    with pytest.raises(SourceNotFoundError):
        await attach_document_version(test_db, old_doc.partition_id, old_doc.id, alien.id, "2")
    attached = await attach_document_version(
        test_db,
        old_doc.partition_id,
        old_doc.id,
        new_doc.id,
        "2.0",
    )
    retry = await attach_document_version(
        test_db,
        old_doc.partition_id,
        old_doc.id,
        new_doc.id,
        "2.0",
    )
    assert attached.id == retry.id
    assert attached.id != new_doc.id and attached.source_id == old_doc.id
    assert {version.id for version in await list_versions(test_db, old_doc.partition_id)} == {
        old_doc.id,
        new_doc.id,
        attached.id,
    }


async def test_same_official_address_preserves_versions(test_db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    pid = "partition-1"
    test_db.add(Partition(id=pid, name=pid, slug=pid, created_by="user-1"))
    await test_db.flush()
    address = "https://docs.example.com/connect"
    first = (
        '<meta property="article:published_time" content="2024-01-01T10:00:00-08:00">'
        "<h1 id='connect'>Connect</h1><p>Legacy mode.</p><script>ignored</script>"
    )
    second = first.replace("Legacy mode", "New mode")

    def fetched(text: str) -> FetchedPage:
        return FetchedPage(
            url=address,
            final_url=address,
            title="Connect",
            content=text,
            content_length=len(text),
            mime_type="text/html",
            fetched_at=datetime.now(UTC),
        )

    old = await store_web_snapshot(test_db, pid, fetched(first), user_id="owner")
    new = await store_web_snapshot(test_db, pid, fetched(second), user_id="owner")
    assert old.source_id == new.source_id
    assert old.id != new.id
    assert (await store_web_snapshot(test_db, pid, fetched(first), user_id="owner")).id == old.id
    assert str(old.published_at) == "2024-01-01"
    assert old.effective_at is None
    assert old.date_provenance == {
        "published_at": {
            "status": "declared",
            "url": address,
            "candidates": [
                {
                    "date": "2024-01-01",
                    "format": "html-meta",
                    "property": "property=article:published_time",
                    "value": "2024-01-01T10:00:00-08:00",
                }
            ],
        }
    }
    old_spans = await list_spans(test_db, pid, old.id, user_id="owner")
    assert await list_versions(test_db, pid) == []
    with pytest.raises(SourceNotFoundError):
        await get_span(test_db, pid, old_spans[0].id, user_id="another-member")
    assert [span.text for span in old_spans] == ["Connect", "Legacy mode."]
    assert old_spans[1].locator["anchor"] == "connect"
    assert await read_original(old) == first.encode()


def test_web_publication_date_uses_schema_and_reports_disagreement():
    from app.verification.web_dates import web_publication_date

    address = "https://docs.example.com/release"
    schema = """
    <script type="application/ld+json">
    {"@context": "https://schema.org", "@graph": [
      {"@type":"TechArticle", "url":"/release#summary", "datePublished":"2024-05-01",
       "dateModified":"2026-01-25"},
      {"@type":"Article", "url":"/another-release", "datePublished":"2025-01-02"},
      {"@type":"Article", "url":"http://[", "datePublished":"2025-01-03"}
    ]}
    </script>
    """
    published, provenance = web_publication_date(schema, address)
    assert str(published) == "2024-05-01"
    assert provenance["published_at"]["candidates"] == [
        {
            "date": "2024-05-01",
            "format": "json-ld",
            "property": "datePublished",
            "value": "2024-05-01",
        }
    ]

    conflict = '<meta property="article:published_time" content="2024-05-02">' + schema
    published, provenance = web_publication_date(conflict, address)
    assert published is None
    assert provenance["published_at"]["status"] == "conflict"
    assert [x["date"] for x in provenance["published_at"]["candidates"]] == [
        "2024-05-02",
        "2024-05-01",
    ]


def test_web_publication_date_does_not_use_modified_or_invalid_dates():
    from app.verification.web_dates import web_publication_date

    html = """
    <meta property="article:modified_time" content="2025-01-01T08:00:00Z">
    <meta itemprop="datePublished" content="2025-02-30">
    <script type="application/ld+json">
    {"@context":"https://schema.org", "dateModified":"2025-03-15"}
    </script>
    <p>Last updated 2025-04-01</p>
    """
    assert web_publication_date(html, "https://docs.example.com/release") == (None, {})


async def test_preview_rechecks_membership_and_withdrawal_at_http_boundary(
    test_db,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    doc, _ = await _new_document(test_db, "exact.txt", b"Exact searchable evidence.")
    pid = doc.partition_id
    user = User(id="viewer", username="viewer", display_name="Viewer", password_hash="fixture")
    member = PartitionMember(partition_id=pid, user_id=user.id, role="viewer")
    test_db.add_all([user, member])
    await prepare_document_version(test_db, pid, doc.id)
    await test_db.commit()

    async def db_dependency():
        yield test_db

    app = FastAPI()
    app.include_router(sources_router, prefix="/api/v1")
    register_error_handlers(app)
    app.dependency_overrides[get_db] = db_dependency
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user.id,
        user.username,
        user.display_name,
        False,
    )
    base = f"/api/v1/partitions/{pid}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"{base}/source-versions/{doc.id}/preview")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"
        preview = response.json()
        original = await client.get(preview["original_url"])
        assert original.content == b"Exact searchable evidence."
        evidence_path = f"{base}/evidence/{preview['spans'][0]['id']}"
        assert (await client.get(evidence_path)).json()["text"] == "Exact searchable evidence."

        await test_db.delete(member)
        await test_db.commit()
        assert (await client.get(evidence_path)).json()["error"]["code"] == "PARTITION_NOT_FOUND"
        test_db.add(PartitionMember(partition_id=pid, user_id=user.id, role="owner"))
        await test_db.commit()
        await DocumentService.delete(
            test_db, PartitionScope(user.id, pid, "owner"), doc.id, BackgroundTasks()
        )
        replacement, _ = await _new_document(
            test_db, "exact.txt", b"Exact searchable evidence.", document_id="replacement"
        )
        await prepare_document_version(test_db, pid, replacement.id)
        await test_db.commit()
        assert (await client.get(evidence_path)).json()["error"]["code"] == "SOURCE_NOT_FOUND"
        assert (await client.get(preview["original_url"])).status_code == 404
        assert (await client.get(f"{base}/source-versions/{replacement.id}/preview")).is_success


def test_pdf_reports_blank_physical_page_and_preserves_coordinates():
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((50, 50), "Short formula x")
        page.set_rotation(90)
        pdf.new_page()
        parsed = parse_document(pdf.tobytes(), ".pdf")
    assert parsed.status == "partial"
    assert parsed.coverage["missing_pages"] == [2]
    assert parsed.spans[0].locator["page"] == 1
    assert parsed.spans[0].locator["rotation"] == 90
    assert len(parsed.spans[0].locator["bbox"]) == 4

    with pymupdf.open() as pdf:
        pdf.new_page()
        parsed = parse_document(pdf.tobytes(), ".pdf")
    assert parsed.status == "failed"
    assert parsed.coverage["issues"] == ["OCR_REQUIRED"]


def test_docx_tracks_document_paragraphs_headings_and_table_cells():
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr(
            "word/document.xml",
            """
          <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
            <w:body>
              <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Table</w:t></w:r></w:p>
              <w:p/>
              <w:p><w:r><w:t>intro</w:t></w:r></w:p>
              <w:tbl><w:tr>
                <w:tc><w:p><w:r><w:t>key</w:t></w:r></w:p></w:tc>
                <w:tc><w:p><w:r><w:t>value</w:t></w:r></w:p></w:tc>
              </w:tr></w:tbl>
            </w:body>
          </w:document>
        """.strip(),
        )
    parsed = parse_document(stream.getvalue(), ".docx")
    assert [span.section for span in parsed.spans] == ["Table"] * 4
    assert parsed.spans[1].locator["paragraph"] == 3
    assert parsed.spans[3].locator == {
        "kind": "docx",
        "table": 1,
        "row": 1,
        "column": 2,
        "start": 0,
        "end": 5,
    }


@pytest.mark.parametrize("condition", ["ok", "hash", "count", "read", "write", "revoked"])
async def test_legacy_sparse_recovery_isolated_from_vectors_and_access_checks(
    test_db, tmp_path, monkeypatch, caplog, condition,
):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "reranker_provider", "none")
    doc, _ = await _new_document(test_db, "manual.md", b"# Usage\n\nlegacy_key = on")
    version = await prepare_document_version(test_db, doc.partition_id, doc.id)
    spans = await list_spans(test_db, doc.partition_id, version.id)
    checksum = verification._manifest((span.id, span.sha256) for span in spans)
    generation = SourceIndexGeneration(
        id="old-bge", source_version_id=version.id, parse_build_id=version.active_build_id,
        embedding_model="BAAI/bge-m3", embedding_profile=None, status="ready",
        span_count=len(spans) + int(condition == "count"),
        sha256="0" * 64 if condition == "hash" else checksum,
    )
    test_db.add(generation)
    version.active_generation_id = generation.id
    await test_db.flush()
    assert await verification.probe_active_generation(test_db) == "rebuild_required"
    never = Mock(side_effect=AssertionError("BGE generation cannot accept Qwen queries"))
    monkeypatch.setattr(verification.EmbeddingFactory, "get_instance", never)
    if condition in {"read", "write"}:
        method = "count" if condition == "read" else "replace_scope"
        monkeypatch.setattr(
            verification.FTSIndex, method, Mock(side_effect=OSError("sensitive file path"))
        )
    if condition == "revoked":
        monkeypatch.setattr(
            verification, "list_spans", AsyncMock(side_effect=SourceNotFoundError())
        )
        with pytest.raises(SourceNotFoundError):
            await verification.retrieve_version(test_db, doc.partition_id, doc.id, "legacy_key")
        never.assert_not_called()
        return
    result = await verification.retrieve_version(
        test_db, doc.partition_id, doc.id, "legacy_key", generation_id=generation.id
    )
    never.assert_not_called()
    assert result.receipt["dense"] == "incompatible"
    assert result.receipt["status"] == "degraded"
    assert "sensitive file path" not in caplog.text
    if condition == "ok":
        assert result.sparse_status == "ok" and result.hits[0].span.text == "legacy_key = on"
    else:
        assert result.sparse_status == "unavailable" and not result.hits
        assert "verification_legacy_sparse_unavailable" in caplog.text
        if condition in {"hash", "count"}:
            assert verification.FTSIndex().count(
                doc.partition_id, verification._sparse_key(generation.id)
            ) == 0


async def test_fts_only_generation_still_has_verifiable_sources(test_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "embedding_provider", "none")
    monkeypatch.setattr(settings, "reranker_provider", "none")

    def forbidden(*args, **kwargs):
        pytest.fail("Disabled dense retrieval must not contact vector services")

    monkeypatch.setattr(verification, "_client", forbidden)
    monkeypatch.setattr(verification, "_dense_search", forbidden)
    monkeypatch.setattr(verification, "_build_dense", forbidden)
    doc, _ = await _new_document(test_db, "guide.md", b"# Scope\n\ncustom_key = on")
    assert await verification.build_generation(test_db, doc.partition_id, doc.id)
    assert await verification.probe_active_generation(test_db) == "ok"
    result = await verification.retrieve_version(test_db, doc.partition_id, doc.id, "custom_key")
    assert result.dense_status == "disabled" and result.sparse_status == "ok"
    assert result.receipt["status"] == "ok"
    assert result.hits[0].span.text == "custom_key = on"


async def test_generation_validates_both_branches_and_retains_previous_on_failure(
    test_db,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "reranker_provider", "none")
    monkeypatch.setattr(settings, "embedding_dimension", 3)
    doc, _ = await _new_document(
        test_db,
        "guide.md",
        b"# First\n\ncustom_key = on\n# Other\n\nvalue",
    )
    client = AsyncQdrantClient(":memory:")

    @asynccontextmanager
    async def local():
        yield client

    class Embeddings:
        def embed_documents(self, texts):
            return [self.embed_query(text) for text in texts]

        def embed_query(self, text):
            return [1.0, 0.0, 0.0] if "custom_key" in text else [0.0, 1.0, 0.0]

    monkeypatch.setattr(verification, "_client", local)
    monkeypatch.setattr(verification.EmbeddingFactory, "get_instance", Embeddings)
    original = await verification.build_generation(test_db, doc.partition_id, doc.id)
    assert original is not None
    result = await verification.retrieve_version(
        test_db,
        doc.partition_id,
        doc.id,
        "custom_key",
        sections=["First"],
    )
    assert result.dense_status == result.sparse_status == "ok"
    assert result.hits[0].span.text == "custom_key = on"
    assert result.receipt["rerank"] == "skipped"
    assert result.receipt["rows"][0]["selected_rank"] == 1
    assert result.receipt["rows"][0]["dense_rank"] == 1
    assert result.receipt["rows"][0]["sparse_rank"] == 1
    assert "custom_key" not in str(result.receipt)
    from app.retrieval.reranker import Ranking

    async def reverse(_query, texts):
        return Ranking(list(reversed(range(len(texts)))), "ok")

    with monkeypatch.context() as ordered:
        ordered.setattr(verification.reranker, "order", reverse)
        reranked = await verification.retrieve_version(
            test_db, doc.partition_id, doc.id, "custom_key", top_k=1
        )
    assert len(reranked.hits) == 1 and len(reranked.receipt["rows"]) > 1
    original_best, new_best = reranked.receipt["rows"][0], reranked.receipt["rows"][-1]
    assert original_best["rrf_rank"] == 1 and original_best["dropped"] == "rank_limit"
    assert new_best["rerank_rank"] == new_best["selected_rank"] == 1
    assert new_best["ordinal"] == reranked.hits[0].span.ordinal
    assert reranked.receipt["rerank"] == "ok"
    assert {hit.span.section for hit in result.hits} == {"First"}
    empty = await verification.retrieve_version(
        test_db,
        doc.partition_id,
        doc.id,
        "custom_key",
        sections=["Missing"],
    )
    assert empty.dense_status == empty.sparse_status == "empty"

    old_collection = verification._collection()
    with monkeypatch.context() as switched_model:
        switched_model.setattr(settings, "embedding_model", "test-different-same-dimension")
        assert verification._collection() != old_collection
        never = Mock(side_effect=AssertionError("mismatched generation loaded embeddings"))
        switched_model.setattr(verification.EmbeddingFactory, "get_instance", never)
        old_result = await verification.retrieve_version(
            test_db, doc.partition_id, doc.id, "custom_key", generation_id=original,
        )
        assert old_result.dense_status == "unavailable"
        assert old_result.sparse_status == "ok"
        assert old_result.receipt["dense"] == "incompatible"
        assert old_result.receipt["status"] == "degraded"
        never.assert_not_called()

    monkeypatch.setattr(sources, "PARSER_VERSION", "cedar-next")
    monkeypatch.setattr(verification, "PARSER_VERSION", "cedar-next")
    monkeypatch.setattr(verification, "_build_dense", AsyncMock(side_effect=OSError()))
    with pytest.raises(OSError):
        await verification.build_generation(test_db, doc.partition_id, doc.id, rebuild=True)
    rows = (await test_db.scalars(select(SourceIndexGeneration))).all()
    assert {row.status for row in rows} == {"failed", "ready"}
    assert (
        await verification.retrieve_version(
            test_db,
            doc.partition_id,
            doc.id,
            "custom_key",
        )
    ).generation_id == original
    monkeypatch.setattr(verification, "_dense_search", AsyncMock(side_effect=OSError()))
    sparse = await verification.retrieve_version(test_db, doc.partition_id, doc.id, "custom_key")
    assert sparse.dense_status == "unavailable" and sparse.sparse_status == "ok"
    verification.FTSIndex().delete_index(doc.partition_id, verification._sparse_key(original))
    unavailable = await verification.retrieve_version(test_db, doc.partition_id, doc.id, "key")
    assert unavailable.dense_status == unavailable.sparse_status == "unavailable"
    assert unavailable.hits == []
    doc.status = "deleting"
    await test_db.flush()
    await verification.delete_document_generations(test_db, doc.partition_id, document_id=doc.id)
    assert (await client.count(verification._collection())).count == 0
    await client.close()


async def test_withdrawal_hides_legacy_derived_answers_but_preserves_user_text(
    test_db,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    doc, _ = await _new_document(test_db, "guide.txt", b"private phrase")
    conv = Conversation(
        id="conversation", partition_id=doc.partition_id, created_by="user-1", title="Conversation"
    )
    test_db.add(conv)
    await test_db.flush()
    user = Message(
        id="user",
        partition_id=doc.partition_id,
        conversation_id=conv.id,
        role="user",
        content="Manual question",
    )
    assistant = Message(
        id="assistant",
        partition_id=doc.partition_id,
        conversation_id=conv.id,
        role="assistant",
        content="private phrase",
        reasoning_content="Look at the private phrase.",
        citations_json=[{"document_id": doc.id}],
        trace_json={"source_text": "private phrase"},
    )
    test_db.add_all([user, assistant])
    await test_db.flush()
    run = AgentRun(
        id="run",
        partition_id=doc.partition_id,
        conversation_id=conv.id,
        requested_by="user-1",
        client_request_id="1",
        user_message_id=user.id,
        assistant_message_id=assistant.id,
        knowledge_base_ids_json=[doc.knowledge_base_id],
        status="completed",
        retrieval_mode="hybrid",
        trace_json={"source_text": "private phrase"},
    )
    test_db.add(run)
    await test_db.flush()

    threads = await redact_document_history(test_db, doc)
    assert threads == [f"{doc.partition_id}:{conv.id}:{run.id}"]
    assert "private phrase" not in assistant.content
    assert assistant.reasoning_content is None
    assert assistant.citations_json == []
    assert assistant.trace_json is None and run.trace_json is None
    assert user.content == "Manual question"
