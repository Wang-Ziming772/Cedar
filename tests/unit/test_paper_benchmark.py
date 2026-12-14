"""Exercise the real scoring, FTS5, in-memory Qdrant and quota controls without weights."""

import json
from pathlib import Path
from types import SimpleNamespace

from langchain_core.documents import Document

from app.agent.nodes import _ensure_document_structure_coverage
from app.core.config import settings
from app.embeddings.factory import EmbeddingFactory
from app.retrieval.reranker import Ranking
from evals.papers import retrieval as bench
from evals.papers.corpus import OriginalPage, Paper, sha


def test_reading_order_preserves_the_original_physical_anchor_not_a_duplicate(tmp_path):
    from app.ingestion.source_parser import ExtractedSpan

    def span(number, text):
        return ExtractedSpan(
            text,
            {"bbox": [0, 0, 100, number * 10], "block": number, "start": 0},
        )

    # Coordinate order: Left / 96 / Right / 96. Two columns move block #2
    # after #4. The repeated value in block #4 must not get credit for #2.
    blocks = [span(1, "Left"), span(3, "Right"), span(4, "96"), span(2, "96")]
    previous = OriginalPage.from_spans(blocks)
    assert previous.text == "Left 96 Right 96"
    current = "Left Right 96 96"
    paper = Paper("one", tmp_path, None, {1: current}, {1: previous})
    case = {"paper": "one", "evidence": [[1, 5, 7, sha(b"96")], [1, 0, 7, sha(b"Left 96")]]}
    assert paper.check(case) == ["96", "Left 96"]
    assert not paper.matches(case, page=1, text="Right 96")
    assert not paper.matches(case, page=1, text="96")
    assert paper.matches(case, page=1, text="96 96") == {0}
    assert paper.matches(case, page=1, text=current) == {0}
    assert paper.mapped(1, 0, 7) is None


def test_page_matches_cannot_replace_evidence_and_failures_stay_in_denominators(tmp_path):
    paper = Paper("one", tmp_path, None, {1: "ten ten other result"})
    case = {"evidence": [[1, 0, 3, "unused"]]}
    hits = [
        Document(page_content=text, metadata={"document_id": doc, "page": 1, "chunk_index": i})
        for i, (doc, text) in enumerate(
            [
                ("two", "ten ten other"),
                ("one", "ten"),
                ("one", "other result"),
                ("one", "ten ten"),
            ]
        )
    ]
    assert not bench.receipt(paper, case, hits[:1])["page_first"]
    part = bench.receipt(paper, case, hits[:3])
    assert part["page_first"] == 2 and not part["first"]
    part = bench.receipt(paper, case, hits)
    assert part["first"] == 4
    report = bench.summarize(
        [
            {"id": "q1", "split": "x", "required": 1, "stages": {"rrf": part}},
            {"id": "q2", "split": "x", "required": 1, "failure": "Error"},
            {"id": "q3", "split": "x", "required": 0, "stages": {}},
        ]
    )["x"]
    assert report["failed"] == ["q2"]
    assert report["metrics"]["rrf"]["mrr"] == 0.125
    assert report["metrics"]["rrf"]["hit_rate"] == 0.5


def test_neighbors_do_not_depend_on_point_id_order_or_fragment_from_another_page():
    def item(index, page):
        return {
            "source_type": "document",
            "document_id": "one",
            "chunk_id": str(index),
            "chunk_index": index,
            "page": page,
        }

    selected = [item(5, 2), item(9, 4)]
    neighbors = [item(10, 4), item(6, 3), item(4, 2)]
    for order in (neighbors, neighbors[::-1]):
        expanded, count = _ensure_document_structure_coverage(selected, order)
        assert count == 1 and expanded[-1]["chunk_index"] == 4


async def test_fixed_pool_rerank_and_index_all_papers_before_query(tmp_path, monkeypatch):
    manifest = {name: {"split": "dev"} for name in ("one", "two")}
    indexed = set()
    queries = []
    chunks = {}
    problems = []
    papers = {}
    for name in manifest:
        docs = [f"{name} passage about retrieval example {i:02d}" for i in range(11)]
        chunks[name] = [
            {"content": text, "chunk_index": i, "page": i + 1, "token_count": 8}
            for i, text in enumerate(docs)
        ]
        papers[name] = Paper(name, Path(name), None, {i + 1: text for i, text in enumerate(docs)})
        problems.append(
            {
                "id": name + "-1",
                "question": name + " retrieval",
                "paper": name,
                "evidence": [[1, 0, len(docs[0]), sha(docs[0].encode())]],
                "expected": "sealed answer",
            }
        )

    class Embeddings:
        def embed_documents(self, texts):
            vectors = []
            for text in texts:
                indexed.update(name for name in manifest if name in text)
                vectors.append([1.0, float(int(text[-2:]))])
            return vectors

        def embed_query(self, query):
            assert indexed == set(manifest)
            queries.append(query)
            return [1.0, 0.0]

    async def chunks_for(paper):
        return chunks[paper.name]

    async def order(question, texts):
        assert question in queries
        assert len(texts) == 11 and all(text.startswith(question.split()[0]) for text in texts)
        return Ranking(sorted(range(11), key=lambda i: texts[i][-2:]), "ok")

    monkeypatch.setattr(settings, "embedding_dimension", 2)
    monkeypatch.setattr(settings, "rerank_top_n", 8)
    monkeypatch.setattr(bench, "benchmark_dir", lambda: tmp_path)
    monkeypatch.setattr(bench, "MANIFEST", manifest)
    monkeypatch.setattr(bench, "cases", lambda split: problems)
    monkeypatch.setattr(bench, "require_services", lambda: None)
    monkeypatch.setattr(Paper, "load", lambda cache, name: papers[name])
    monkeypatch.setattr(Paper, "chunks", chunks_for)
    monkeypatch.setattr(EmbeddingFactory, "get_instance", lambda: Embeddings())
    monkeypatch.setattr(bench, "reranker", SimpleNamespace(order=order, is_loaded=True))
    await bench.run(tmp_path, "dev", full=True)
    assert queries == ["one retrieval", "two retrieval"]
    report = json.loads((tmp_path / "paper-summary.json").read_text())
    assert report["missing"] == [] and not report["results"]["dev"]["failed"]
    metrics = report["results"]["dev"]["metrics"]
    assert metrics["reranked"]["hit_count"] == 2
    assert metrics["dense_pool"]["hits_examined"] == 22
    assert report["cutoffs"]["pool"] == report["candidate_limit"]
    assert metrics["legacy_cap4"]["hits_examined"] == 8
    assert metrics["selected8"]["hits_examined"] == 16
    assert metrics["with_neighbors"]["hits_examined"] == 18
    for row in (tmp_path / "paper-rows.jsonl").read_text().splitlines():
        stages = json.loads(row)["stages"]
        for branch in ("dense", "fts5"):
            assert stages[branch]["chunks"] == stages[branch + "_pool"]["chunks"][:8]
        assert stages["rrf"]["chunks"] == stages["pool"]["chunks"][:8]
        assert stages["with_neighbors"]["chunks"][-1] == [9, 8]
