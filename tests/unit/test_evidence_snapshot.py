"""Regression coverage for v1.2 Stage C cross-turn document evidence."""

from __future__ import annotations

from app.agent.evidence_snapshot import (
    build_document_evidence_snapshot,
    filter_snapshot_for_ready_documents,
    should_carry_document_snapshot,
    snapshot_to_document_evidence,
)


def test_document_snapshot_uses_chunk_identity_not_per_turn_source_number() -> None:
    snapshot = build_document_evidence_snapshot([
        {
            "source_id": "S9",
            "source_type": "document",
            "title": "DSAP_AAAI2026.pdf",
            "quote": "The paper reports the ablation result.",
            "document_id": "doc-dsap",
            "chunk_id": "chunk-17",
            "page": 8,
        }
    ])

    assert snapshot == {
        "version": 1,
        "items": [
            {
                "evidence_id": "document:doc-dsap:chunk:chunk-17",
                "source_type": "document",
                "document_id": "doc-dsap",
                "chunk_id": "chunk-17",
                "title": "DSAP_AAAI2026.pdf",
                "page": 8,
                "section": None,
                "content": "The paper reports the ablation result.",
            }
        ],
    }
    hydrated = snapshot_to_document_evidence(snapshot)
    assert hydrated[0]["evidence_id"] == "document:doc-dsap:chunk:chunk-17"
    assert hydrated[0]["content"] == "The paper reports the ablation result."


def test_document_snapshot_is_only_carried_for_explicit_cross_turn_verification() -> None:
    assert should_carry_document_snapshot("重新核验最新资料并与上一轮文档结论对比")
    assert should_carry_document_snapshot("请更新并验证此前的文档结论")
    assert should_carry_document_snapshot("请重新检索上一轮引用的论文并更新结论")
    assert should_carry_document_snapshot("这篇论文是否明确披露了训练数据来源？")
    assert should_carry_document_snapshot("请核验该文档有没有报告消融实验。")
    assert not should_carry_document_snapshot("请解释 DSAP 的基本原理")
    assert not should_carry_document_snapshot("请根据最新资料解释 DSAP 的基本原理")
    assert not should_carry_document_snapshot("把上一段改写得更简短")


def test_snapshot_drops_a_document_that_is_no_longer_ready() -> None:
    evidence = [
        {"document_id": "ready-doc", "evidence_id": "ready"},
        {"document_id": "deleting-doc", "evidence_id": "deleting"},
    ]

    assert filter_snapshot_for_ready_documents(evidence, ["ready-doc"]) == [
        {"document_id": "ready-doc", "evidence_id": "ready"}
    ]
