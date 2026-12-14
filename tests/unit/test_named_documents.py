"""Regression tests for deterministic named-document resolution."""

from __future__ import annotations

try:
    from app.agent.named_documents import resolve_named_documents
except ModuleNotFoundError:
    resolve_named_documents = None


def test_unique_lowercase_acronym_resolves_to_the_uploaded_document() -> None:
    """A unique paper acronym must select its file before any LLM rewriting."""
    assert resolve_named_documents is not None, "named document resolver is required"

    result = resolve_named_documents(
        "请详细整理 dsap 这篇文章",
        [
            {"document_id": "dsap-doc", "original_name": "DSAP_AAAI2026.pdf"},
            {"document_id": "rag-doc", "original_name": "Agentic_RAG.md"},
        ],
    )

    assert result == {
        "status": "matched",
        "document_ids": ["dsap-doc"],
        "document_names": ["DSAP_AAAI2026.pdf"],
        "protected_aliases": ["dsap", "dsap_aaai2026", "dsap_aaai2026.pdf"],
    }


def test_shared_acronym_is_ambiguous_instead_of_silently_selecting_a_file() -> None:
    assert resolve_named_documents is not None

    result = resolve_named_documents(
        "整理 DSAP 的内容",
        [
            {"document_id": "a", "original_name": "DSAP_A.pdf"},
            {"document_id": "b", "original_name": "DSAP_B.pdf"},
        ],
    )

    assert result["status"] == "ambiguous"
    assert result["document_ids"] == []


def test_more_specific_filename_wins_over_a_shared_acronym() -> None:
    assert resolve_named_documents is not None

    result = resolve_named_documents(
        "请整理 DSAP_A.pdf",
        [
            {"document_id": "a", "original_name": "DSAP_A.pdf"},
            {"document_id": "b", "original_name": "DSAP_B.pdf"},
        ],
    )

    assert result["status"] == "matched"
    assert result["document_ids"] == ["a"]
