"""Small deterministic counterexamples for the paper-reading retrieval path."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.documents import Document

from app.agent.evidence_path import evidence_path, grade_keys
from app.agent.nodes import (
    _docs_to_evidence,
    _ensure_document_structure_coverage,
    _extract_inline_citations,
)
from app.agent.web_evidence import merge_separated_evidence
from app.core.config import settings
from app.core.errors import VectorStoreUnavailableError
from app.llm.token_budget import TokenBudget
from app.retrieval.dense import DenseRetriever
from app.retrieval.diagnostics import RetrievalUnavailableError
from app.retrieval.fusion import HybridRetriever
from app.retrieval.reranker import reranker
from app.retrieval.sparse import FTSIndex, SparseRetriever
from app.verification.comparison import Passage
from app.verification.engine import _search_local


def docs(sources: str) -> list[Document]:
    return [
        Document(
            id=f"{src}{i}",
            page_content=f"private excerpt {i}",
            metadata={
                "document_id": src,
                "chunk_id": f"{src}{i}",
                "query_matches": ["secret query"],
            },
        )
        for i, src in enumerate(sources)
    ]


def hybrid(dense, sparse) -> HybridRetriever:
    def branch(result):
        return SimpleNamespace(
            retrieve=(
                AsyncMock(side_effect=result)
                if isinstance(result, BaseException)
                else AsyncMock(return_value=result)
            )
        )

    return HybridRetriever(dense_retriever=branch(dense), sparse_retriever=branch(sparse))


@pytest.mark.parametrize(
    ("correct", "wrong", "question"),
    [
        ("C++", "C#", "C++ API 支持情况"),
        ("C#", "C++", "C# API 支持情况"),
        ("v1.2-beta", "v1.2+beta", "v1.2-beta 新功能"),
        ("v1.2+beta", "v1.2-beta", "v1.2+beta 新功能"),
        ("Qwen3-0.6B", "Qwen3-0.6B-plus", "请看 Qwen3-0.6B 的结果"),
        ("API.foo()", "API.foo(12)", "API.foo() 默认值"),
        ("Table 3", "Table 30", "表3的Recall值"),
    ],
)
@pytest.mark.asyncio
async def test_exact_identifier_survives_sql_limit_and_preserves_original(
    tmp_path,
    correct,
    wrong,
    question,
):
    index = FTSIndex(tmp_path / "search.sqlite")
    index.upsert_document(
        "p",
        "kb",
        "doc",
        [
            {"chunk_id": "wrong", "content": f"{wrong} API " * 9},
            {"chunk_id": "correct", "content": f"observation ({correct}) " + "more text " * 100},
        ],
    )
    index.upsert_document("other", "kb", "doc", [{"chunk_id": "private", "content": correct}])
    found = await SparseRetriever(index).retrieve([question], "p", ["kb"], top_k=1)
    assert found[0].id == "correct"
    assert found[0].metadata["exact_hits"] == 1
    assert correct in found[0].page_content


@pytest.mark.asyncio
async def test_file_coverage_uses_one_embedding_and_only_scoped_backfill(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "reranker_provider", "none")
    queries = []
    calls = []

    async def search(**kwargs):
        scope = {c.key: c.match.model_dump() for c in kwargs["query_filter"].must}
        assert scope["partition_id"]["value"] == "p"
        assert scope["knowledge_base_id"]["any"] == ["kb"]
        target = scope["document_id"].get("value")
        calls.append(target)
        source = target or "A"
        if source == "C":
            raise TimeoutError
        return SimpleNamespace(
            points=[
                SimpleNamespace(
                    id=f"{source}{i}",
                    payload={"document_id": source, "content": f"match {i}"},
                    score=0.9,
                )
                for i in range(kwargs["limit"])
            ]
        )

    dense = DenseRetriever(
        embeddings=SimpleNamespace(embed_query=lambda q: queries.append(q) or [0.5]),
        qdrant_client=SimpleNamespace(query_points=search),
    )
    index = FTSIndex(tmp_path / "search.sqlite")
    for key, count in [("A", 6), ("B", 1), ("private", 3)]:
        index.upsert_document(
            "p",
            "kb",
            key,
            [
                {"chunk_id": f"{key}{i}", "document_id": key, "content": "match"}
                for i in range(count)
            ],
        )
    sparse = SparseRetriever(index)
    retriever = HybridRetriever(dense_retriever=dense, sparse_retriever=sparse)
    ranked = await retriever.retrieve(
        ["match"],
        "p",
        ["kb"],
        document_ids=["A", "B", "C"],
        dense_top_k=2,
        sparse_top_k=2,
    )
    assert queries == ["match"] and calls == [None, "B", "C"]
    assert ranked.report["dense"] == "partial" and ranked.report["status"] == "degraded"
    assert {d.metadata["document_id"] for d in ranked} == {"A", "B"}
    backfilled = next(doc for doc in ranked if doc.id == "B0")
    assert backfilled.metadata["sparse_rank"] == backfilled.metadata["dense_rank"] == 3
    assert ranked[0].metadata["document_id"] == "A"
    assert "private" not in str(ranked.report)


@pytest.mark.asyncio
async def test_explicit_multi_file_scope_also_bounds_injected_retrievers(monkeypatch):
    monkeypatch.setattr(settings, "reranker_provider", "none")
    found = await hybrid(docs("XAB"), docs("Z")).retrieve(
        ["query"], "p", ["kb"], document_ids=["A", "B"]
    )
    assert [doc.metadata["document_id"] for doc in found] == ["A", "B"]


@pytest.mark.asyncio
async def test_dense_failure_cannot_be_mistaken_for_no_hits():
    embedding = SimpleNamespace(embed_query=lambda _: (_ for _ in ()).throw(RuntimeError()))
    with pytest.raises(VectorStoreUnavailableError):
        await DenseRetriever(embeddings=embedding).retrieve(["a", "b"], "p", ["kb"])
    with pytest.raises(RetrievalUnavailableError):
        await hybrid(RuntimeError("secret"), RuntimeError()).retrieve(["a"], "p", ["kb"])
    with pytest.raises(asyncio.CancelledError):
        await hybrid(asyncio.CancelledError(), []).retrieve(["a"], "p", ["kb"])
    partial = await hybrid(RuntimeError("private content"), docs("A")).retrieve(["a"], "p", ["kb"])
    assert partial.report["status"] == "degraded" and partial.report["dense"] == "unavailable"
    assert "private" not in str(partial.report)
    empty = await hybrid([], []).retrieve(["a"], "p", ["kb"])
    assert not empty and empty.report["status"] == "empty"
    unreadable = await hybrid([], []).retrieve(["a"], "p", ["kb"], document_ids=[])
    assert unreadable.report["status"] == "unreadable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("inputs", "expected"),
    [
        ("AAAAAAAA", "AAAAAAAA"),
        ("AAAAAABBBB", "AAAAAABB"),
        ("AAAAAAAAAB", "AAAAAAAB"),
    ],
)
async def test_only_one_relevance_quota_and_best_hit_reserved(monkeypatch, inputs, expected):
    monkeypatch.setattr(settings, "reranker_provider", "none")
    monkeypatch.setattr(settings, "rerank_top_n", 8)
    ranked = await hybrid(docs(inputs), []).retrieve(
        ["secret query"],
        "p",
        ["kb"],
        document_ids=list(dict.fromkeys(inputs)),
    )
    items = _docs_to_evidence(ranked)
    selected, _ = TokenBudget.fit_evidence_within_budget("q", items, "")
    assert "".join(item["document_id"] for item in selected) == expected
    if inputs.endswith("B"):
        selected, _ = TokenBudget.fit_evidence_within_budget(
            "",
            items,
            "",
            target_document_ids=["A", "B"],
            max_context_tokens=2
            * TokenBudget.count_tokens(TokenBudget.build_context_block(items[:1]) + "\n\n"),
        )
        assert [item["document_id"] for item in selected] == ["A", "B"]


@pytest.mark.asyncio
async def test_grade_failure_uses_last_successful_ranking_and_path_is_private(monkeypatch):
    monkeypatch.setattr(reranker, "order", AsyncMock(return_value=[2, 1, 0]))
    ranked = await hybrid(docs("ABC"), []).retrieve(["secret query"], "p", ["kb"])
    retained, _ = merge_separated_evidence(
        _docs_to_evidence(ranked),
        [],
        grade=None,
        queries=[],
        needs_fresh_information=False,
        official_required=False,
        provider_score_threshold=0,
        web_floor=0,
    )
    assert [item["document_id"] for item in retained] == ["C", "B", "A"]
    path = evidence_path(
        {
            "retrieval_reports": [ranked.report],
            "graded_keys": grade_keys(retained[:2]),
            "relevant_evidence": retained[:1],
            "citations": [{"source_id": "S1"}],
            "trace": [{"node": "generate_answer", "duration_ms": 77}],
        }
    )
    first, second, third = path["rounds"][0]["rows"]
    assert third["rrf_rank"] == 3 and third["rerank_rank"] == 1 and third["cited"]
    assert first["dropped"] == "grade" and second["dropped"] == "context_budget"
    assert "private excerpt" not in str(path) and "secret query" not in str(path)


@pytest.mark.asyncio
async def test_failed_rerank_reverts_to_rrf_with_warning(monkeypatch, caplog):
    from app.embeddings.service import InferenceError

    monkeypatch.setattr(settings, "reranker_provider", "remote_api")

    async def fail(*args):
        raise InferenceError("private text")

    monkeypatch.setattr(reranker, "_scores", fail)
    results = await hybrid(docs("ABC"), []).retrieve(["q"], "p", ["kb"])
    assert [d.metadata["document_id"] for d in results] == list("ABC")
    assert results.report["rerank"] == "unavailable" and "RRF" in caplog.text
    assert "private text" not in caplog.text


@pytest.mark.asyncio
async def test_targeted_verification_preserves_rank_and_original_locator(monkeypatch):
    @asynccontextmanager
    async def session():
        yield object()

    ctx = SimpleNamespace(
        session_factory=session,
        partition_id="partition",
        inputs={"source_generations": {"v": "gen"}, "source_builds": {"v": "build"}},
    )
    passages = [Passage(k, "old", "v", "alpha", "", i, {}) for i, k in enumerate("ABCD")]
    result = SimpleNamespace(
        hits=[SimpleNamespace(span=SimpleNamespace(id=k)) for k in "XDCA"],
        dense_status="ok",
        sparse_status="ok",
    )
    monkeypatch.setattr(
        "app.retrieval.verification.retrieve_version", AsyncMock(return_value=result)
    )
    coverage = {"old": {}}
    matches = await _search_local(ctx, {"old": passages}, "alpha", coverage, [])
    assert [p.id for p in matches] == list("DCAB")
    assert matches[:1] == [passages[3]]
    assert coverage["old"]["ranked_hits"][0][0] == {"rank": 1, "ordinal": 3, "span_id": "D"}


def test_structural_reads_share_budget_and_disclose_incomplete_scope():
    from app.agent.document_reading import blend_readings, remaining_files
    from app.agent.evidence_path import scope_instruction

    targeted = ["private-a", "private-b", "private-c", "missing"]
    focused = [
        {
            "source_type": "document",
            "document_id": key,
            "span_id": f"{key}-{i}",
            "structure_rank": i,
            "title": "private title",
        }
        for key in targeted[:2]
        for i in range(1, 9)
    ]
    assert remaining_files(targeted, focused) == targeted[2:]
    assert remaining_files(None, []) is None
    fallback = [{"source_type": "document", "document_id": "private-c", "chunk_id": "chunk"}]
    admitted = blend_readings(focused, fallback)
    assert len(admitted) == 8
    assert [s["document_id"] for s in admitted[:3]] == targeted[:3]
    assert all(s["reading_coverage"]["selection_truncated"] for s in admitted if "span_id" in s)
    state = {
        "target_document_ids": targeted,
        "document_evidence": admitted,
        "relevant_evidence": admitted[:2],
        "citations": [{"source_id": "S2"}],
        "trace": [{"node": "generate_answer"}],
    }
    result = evidence_path(state)
    assert result["files"] == {"requested": 4, "retrieved": 3, "included": 2, "cited": 1}
    assert "private" not in str(result)
    instruction = scope_instruction(state, admitted[:2])
    assert "2 of 4" in instruction and "private" not in instruction
    assert not scope_instruction({"target_document_ids": targeted[:2]}, admitted[:2])


def test_adjacent_context_keeps_one_extra_within_token_and_explicit_document_limits(monkeypatch):
    monkeypatch.setattr(settings, "rerank_top_n", 8)
    monkeypatch.setattr(settings, "max_chunks_per_document", 4)
    items = [
        {
            "source_type": "document",
            "document_id": "one",
            "chunk_id": f"chunk-{i}",
            "chunk_index": i,
            "content": "text",
            "rerank_rank": i + 1,
            "source_id": "S33",
        }
        for i in range(10)
    ]
    expanded, added = _ensure_document_structure_coverage(items[:8], items)
    assert added == 1 and expanded[-1]["structure_neighbor"]
    assert "structure_neighbor" not in items[8]
    extra = {**items[9], "structure_neighbor": True}
    fitted, _ = TokenBudget.fit_evidence_within_budget("", [*expanded, extra], "")
    assert fitted == expanded
    for limits in [
        {"max_chunks_per_document": 8},
        {
            "max_context_tokens": 8
            * TokenBudget.count_tokens(TokenBudget.build_context_block(items[:1]) + "\n\n")
        },
    ]:
        kept, _ = TokenBudget.fit_evidence_within_budget("", expanded, "", **limits)
        assert kept == items[:8]
    path = evidence_path(
        {
            "adjacent_keys": grade_keys(expanded[-1:]),
            "graded_keys": grade_keys(expanded),
            "relevant_evidence": fitted,
            "citations": [{"source_id": "S9"}],
            "trace": [{"node": "generate_answer"}],
            "target_document_ids": ["one"],
        }
    )
    assert path["files"]["cited"] == 1
    assert path["rounds"][0]["status"] == "adjacent"
    row = path["rounds"][0]["rows"][0]
    assert row["cited"] and row["context"] == "S9" and row["grade_rank"] == 9
    refs, _ = _extract_inline_citations("No evidence 【S0】", fitted)
    assert not refs


def test_grade_and_generate_share_pdf_locators_without_interpreting_the_filename_as_markup():
    from app.agent.nodes import _build_numbered_evidence_text
    from app.agent.web_evidence import build_separated_evidence_text

    item = {
        "source_type": "document",
        "title": 'folder/private/x" <new>.pdf',
        "page": 3,
        "section": "Results\nFirst task",
        "content": "System A  35.8",
    }
    grade = _build_numbered_evidence_text([item])
    mixed = build_separated_evidence_text([item], [], queries=[], web_char_limit=100)
    for payload in (grade, mixed):
        assert "PDF page: 3" in payload
        assert "Results First task" in payload
        assert "private/" not in payload
    prompt = TokenBudget.build_context_block([item])
    assert 'page="3" file="x&quot; &lt;new&gt;.pdf" section="Results First task"' in prompt
    assert "private/" not in prompt and item["content"] in prompt
    for page in [None, 0, -1, True, '" bad="value']:
        no_page = {**item, "page": page}
        assert "PDF page:" not in _build_numbered_evidence_text([no_page])
        assert " page=" not in TokenBudget.build_context_block([no_page])


@pytest.mark.parametrize(
    "text",
    [
        "请追溯你刚才给出的 Eval 分数。它在原论文第几页、哪个表、哪一行？请附该行原文。",
        "这个数字在哪页？",
        "第几页？",
        "请给出原文",
        "What page is that on?",
        "Where is this number reported?",
    ],
)
async def test_location_followup_carries_only_the_previous_question_across_same_file(text):
    from langchain_core.messages import AIMessage, HumanMessage

    from app.agent.evidence_snapshot import locator_topic, should_carry_document_snapshot
    from app.agent.nodes import make_plan_document_queries_node, make_prepare_question_node

    question = "模型 A 在 Dataset XYZ 的 Eval MRR@10 得分是多少？"
    item = {"source_type": "document", "document_id": "doc", "content": "old quote"}
    state = {
        "original_question": text,
        "source_lock": "named_document",
        "retrieval_mode": "documents",
        "knowledge_base_ids": ["kb"],
        "selected_document_ids": ["doc"],
        "target_document_ids": ["doc"],
        "prior_document_evidence": [item],
        "context_source_citations": [item],
        "messages": [HumanMessage(content=question), AIMessage(content="old answer")],
    }
    assert should_carry_document_snapshot(text)
    assert locator_topic(state) == question
    prepared = await make_prepare_question_node(None)(state)
    assert question in prepared["standalone_question"] and not prepared["answer_sections"]
    assert "old answer" not in prepared["standalone_question"]
    plan = await make_plan_document_queries_node(None)({**state, **prepared})
    assert "Dataset XYZ" in plan["document_queries"][0]
    assert "old quote" not in str(plan)
    for changes in [
        {"target_document_ids": ["doc2"]},
        {"target_document_ids": ["doc", "doc2"]},
        {"prior_document_evidence": []},
        {"context_source_citations": [{**item, "source_type": "web"}]},
        {"context_source_citations": [item, {**item, "document_id": "doc2"}]},
        {"messages": [HumanMessage(content=question)]},
        {"original_question": "请解释另一个网络的组成"},
    ]:
        assert locator_topic({**state, **changes}) is None
