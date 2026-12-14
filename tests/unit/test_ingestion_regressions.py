"""Regression tests for document extraction and chunk identity."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from app.core.config import settings
from app.embeddings.profile import vector_collection
from app.ingestion.indexer import Indexer, _make_chunk_point_id, _sha256
from app.ingestion.loaders import TextLoader
from app.ingestion.splitter import ChunkSplitter


def test_markdown_loader_preserves_preface_and_all_sections() -> None:
    segments = TextLoader._split_markdown(
        "Document preface.\n\n# First\nFirst body.\n\n# Second\nSecond body."
    )

    assert [segment["section"] for segment in segments] == [None, "First", "Second"]
    assert "Document preface" in segments[0]["text"]
    assert "First body" in segments[1]["text"]
    assert "Second body" in segments[2]["text"]


def test_segment_splitter_indexes_entire_document_continuously() -> None:
    segments = [
        {"text": "Page one repeated text.", "page": 1, "section": None},
        {"text": "Page one repeated text.", "page": 2, "section": None},
        {"text": "Final section text.", "page": 3, "section": "Final"},
    ]

    chunks = ChunkSplitter(chunk_size=200, chunk_overlap=20).split_segments(segments)

    assert [chunk["chunk_index"] for chunk in chunks] == list(range(len(chunks)))
    assert {chunk["page"] for chunk in chunks} == {1, 2, 3}
    assert chunks[0]["chunk_index"] != chunks[1]["chunk_index"]


def test_splitter_handles_oversized_segments_ending_in_a_separator() -> None:
    text = ("first sentence " * 90) + "\n\n" + ("second sentence " * 90) + "\n\n"

    chunks = ChunkSplitter(chunk_size=200, chunk_overlap=20).split_text(text)

    assert chunks
    assert all(len(chunk["text"]) <= 200 for chunk in chunks)
    assert all(len(chunk["text"]) >= 20 for chunk in chunks)
    assert [chunk["chunk_index"] for chunk in chunks] == list(range(len(chunks)))


async def test_document_indexer_interleaves_embedding_and_qdrant_upserts(monkeypatch) -> None:
    monkeypatch.setattr(settings, "embedding_batch_size", 2)
    monkeypatch.setattr(settings, "qdrant_upsert_batch_size", 3)
    events = []

    def embed(texts):
        indices = [int(text.rsplit(" ", 1)[1]) for text in texts]
        events.append(("embed", indices))
        return [[float(index)] for index in indices]

    async def upsert(*, collection_name, points, wait):
        assert collection_name == vector_collection()
        assert wait is True
        events.append(("upsert", [point.payload["chunk_index"] for point in points]))

    def publish_sparse(partition_id, kb_id, document_id, rows):
        assert (partition_id, kb_id, document_id) == ("partition", "kb", "doc")
        events.append(("sparse", [row["chunk_index"] for row in rows]))

    embeddings = Mock()
    embeddings.embed_documents.side_effect = embed
    qdrant = AsyncMock()
    qdrant.upsert.side_effect = upsert
    fts = Mock()
    fts.upsert_document.side_effect = publish_sparse
    document = SimpleNamespace(
        partition_id="partition", knowledge_base_id="kb", id="doc", original_name="fixture.md"
    )
    chunks = [
        {"content": f"Test chunk {index}", "chunk_index": index, "page": index + 1}
        for index in range(7)
    ]

    indexer = Indexer(embeddings=embeddings, qdrant_client=qdrant, fts_index=fts)

    assert await indexer.index_document(document, chunks) == 7
    assert events == [
        ("embed", [0, 1]),
        ("embed", [2, 3]),
        ("upsert", [0, 1, 2]),
        ("embed", [4, 5]),
        ("upsert", [3, 4, 5]),
        ("embed", [6]),
        ("upsert", [6]),
        ("sparse", list(range(7))),
    ]
    points = [point for call in qdrant.upsert.await_args_list for point in call.kwargs["points"]]
    assert [point.id for point in points] == [
        _make_chunk_point_id("partition", "doc", chunk["chunk_index"], _sha256(chunk["content"]))
        for chunk in chunks
    ]
    assert [point.vector for point in points] == [[float(index)] for index in range(7)]
    assert fts.upsert_document.call_args.args[-1] == [point.payload for point in points]
