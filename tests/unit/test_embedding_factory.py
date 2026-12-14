"""The public build uses optional HTTP services. These tests never reach the network."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import Settings, settings
from app.embeddings.factory import EmbeddingFactory
from app.embeddings.profile import embedding_profile
from app.embeddings.service import InferenceError
from app.ingestion.indexer import Indexer
from app.retrieval.dense import DenseRetriever
from app.retrieval.fusion import HybridRetriever
from app.retrieval.reranker import RerankerFactory


@pytest.fixture
def services(monkeypatch):
    for key, value in {
        "embedding_provider": "openai_compatible",
        "embedding_base_url": "http://127.0.0.1:8100/v1",
        "embedding_api_key": SecretStr("mock-embedding"),
        "embedding_dimension": 2,
        "embedding_batch_size": 2,
        "embedding_send_dimensions": True,
        "reranker_provider": "remote_api",
        "reranker_base_url": "http://127.0.0.1:8200/v1",
        "reranker_api_key": SecretStr("mock-rerank"),
        "reranker_batch_size": 2,
    }.items():
        monkeypatch.setattr(settings, key, value)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://public.example/v1",
        "https://a:b@example.org",
        "https://example.org/?key=demo",
        "file:///tmp",
        "https://example.org/#fragment",
    ],
)
def test_requires_safe_service_address(url):
    with pytest.raises(ValueError):
        Settings(_env_file=None, embedding_provider="openai_compatible", embedding_base_url=url)


def test_endpoint_changes_vector_space_but_key_rotation_does_not(services, monkeypatch):
    first = embedding_profile()
    monkeypatch.setattr(settings, "embedding_api_key", SecretStr("rotated"))
    assert embedding_profile() == first
    monkeypatch.setattr(settings, "embedding_base_url", "https://service.example/v1")
    assert embedding_profile() != first


def test_embedding_protocol(services):
    inputs = []

    def reply(req):
        assert req.url.path == "/v1/embeddings"
        assert req.headers["authorization"] == "Bearer mock-embedding"
        body = json.loads(req.content)
        assert body["dimensions"] == 2
        inputs.append(body["input"])
        rows = [
            {"index": i, "embedding": [3, 4] if i == 0 else [0, 2]}
            for i in range(len(body["input"]))
        ]
        return httpx.Response(200, json={"data": rows[::-1]})

    port = EmbeddingFactory(transport=httpx.MockTransport(reply))
    assert port.embed_documents([]) == []
    assert port.embed_documents(["a", "b", "c"]) == [[0.6, 0.8], [0, 1], [0.6, 0.8]]
    assert port.embed_query("x") == [0.6, 0.8]
    assert inputs == [
        ["a", "b"],
        ["c"],
        [f"Instruct: {settings.embedding_query_instruction}\nQuery: x"],
    ]
    assert port.verify_embeddings()


@pytest.mark.parametrize("vector", [[1], [1, 2, 3], [0, 0], [False, 3], ["0", 3]])
def test_invalid_vector_fails_closed(services, vector):
    def reply(req):
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": vector}]})

    with pytest.raises(InferenceError):
        EmbeddingFactory(transport=httpx.MockTransport(reply)).embed_query("x")


def test_errors_do_not_include_service_body(services):
    def reply(req):
        return httpx.Response(401, text="mock-embedding private-document")

    with pytest.raises(InferenceError, match="401") as err:
        EmbeddingFactory(transport=httpx.MockTransport(reply)).embed_query("private-document")
    assert "mock-embedding" not in str(err.value)
    assert "private-document" not in str(err.value)


async def test_reranking_and_stable_fallback(services):
    def reply(req):
        assert req.url.path == "/v1/rerank"
        assert req.headers["authorization"] == "Bearer mock-rerank"
        body = json.loads(req.content)
        docs = body["documents"]
        assert body["top_n"] == len(docs)
        rows = [{"index": i, "relevance_score": float(doc)} for i, doc in enumerate(docs)]
        if docs == ["0.9", "0.8"]:
            rows[0]["index"] = 1
        return httpx.Response(200, json={"results": rows[::-1]})

    port = RerankerFactory(transport=httpx.MockTransport(reply))
    ranking = await port.order("q", ["0.1", "0.5", "0.5"])
    assert ranking.status == "ok" and ranking == [1, 2, 0]
    original = await port.order("q", ["0.1", "0.5", "0.9", "0.8"])
    assert original.status == "unavailable" and original == [0, 1, 2, 3]


async def test_cancellation_propagates(services):
    def cancel(req):
        raise asyncio.CancelledError()

    port = RerankerFactory(transport=httpx.MockTransport(cancel))
    with pytest.raises(asyncio.CancelledError):
        await port.order("q", ["a", "b"])


async def test_disabled_services_index_search_and_resolve_citations(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "embedding_provider", "none")
    monkeypatch.setattr(settings, "reranker_provider", "none")
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))

    def fail(*args, **kwargs):
        pytest.fail("A disabled model or vector service was invoked")

    monkeypatch.setattr(EmbeddingFactory, "embed_documents", fail)
    monkeypatch.setattr(DenseRetriever, "_get_client", fail)
    monkeypatch.setattr(Indexer, "_get_client", fail)
    doc = SimpleNamespace(partition_id="p", id="doc", knowledge_base_id="kb", original_name="x.md")
    chunks = [{"chunk_index": i, "content": t} for i, t in enumerate(["a", "neural", "b"])]
    assert await Indexer().index_document(doc, chunks) == 3
    search = HybridRetriever(dense_retriever=DenseRetriever())
    hits = await search.retrieve(["neural"], "p", ["kb"])
    assert hits.report["dense"] == "disabled" and hits.report["status"] == "ok"
    assert hits[0].page_content == "neural"
    adapter = DenseRetriever()
    scope = {"partition_id": "p", "knowledge_base_ids": ["kb"], "document_ids": ["doc"]}
    nearby = await adapter.retrieve_adjacent_chunks(anchors=[hits[0].metadata], **scope)
    assert [d.page_content for d in nearby] == ["a", "neural", "b"]
    ids = [hits[0].metadata["chunk_id"]]
    assert (await adapter.retrieve_exact_chunks(chunk_ids=ids, **scope))[0].page_content == "neural"
    for key, value in [
        ("partition_id", "other"),
        ("knowledge_base_ids", ["other"]),
        ("document_ids", ["other"]),
        ("document_ids", []),
    ]:
        assert not await adapter.retrieve_exact_chunks(chunk_ids=ids, **{**scope, key: value})
