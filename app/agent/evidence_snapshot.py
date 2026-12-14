"""Stable, privacy-safe document evidence snapshots for cross-turn verification."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any


def document_evidence_id(
    document_id: object,
    chunk_id: object,
    content_sha256: object = None,
) -> str | None:
    """Return an identity which stays stable when per-turn ``S1`` labels change."""

    document = str(document_id or "").strip()
    chunk = str(chunk_id or "").strip()
    if document and chunk:
        return f"document:{document}:chunk:{chunk}"

    digest = str(content_sha256 or "").strip()
    if document and digest:
        return f"document:{document}:sha256:{digest}"
    return None


def build_document_evidence_snapshot(
    citations: Iterable[Mapping[str, object]],
) -> dict[str, object]:
    """Persist cited document facts without retaining volatile source-number labels."""

    items: list[dict[str, object]] = []
    seen: set[str] = set()
    for citation in citations:
        if citation.get("source_type") != "document":
            continue

        document_id = citation.get("document_id")
        chunk_id = citation.get("chunk_id")
        evidence_id = str(citation.get("evidence_id") or "").strip() or document_evidence_id(
            document_id,
            chunk_id,
            citation.get("content_sha256"),
        )
        content = str(citation.get("quote") or citation.get("content") or "").strip()
        if not evidence_id or not content or evidence_id in seen:
            continue

        seen.add(evidence_id)
        items.append(
            {
                "evidence_id": evidence_id,
                "source_type": "document",
                "document_id": str(document_id or "") or None,
                "chunk_id": str(chunk_id or "") or None,
                "title": str(citation.get("title") or ""),
                "page": citation.get("page"),
                "section": citation.get("section"),
                "content": content,
            }
        )

    return {"version": 1, "items": items}


def snapshot_to_document_evidence(snapshot: object) -> list[dict[str, Any]]:
    """Hydrate a validated snapshot into evidence accepted by the graph state."""

    if not isinstance(snapshot, Mapping) or snapshot.get("version") != 1:
        return []
    raw_items = snapshot.get("items")
    if not isinstance(raw_items, list):
        return []

    evidence: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, Mapping) or item.get("source_type") != "document":
            continue
        evidence_id = str(item.get("evidence_id") or "").strip()
        content = str(item.get("content") or "").strip()
        if not evidence_id or not content or evidence_id in seen:
            continue

        seen.add(evidence_id)
        evidence.append(
            {
                "evidence_id": evidence_id,
                "content": content,
                "source_type": "document",
                "document_id": item.get("document_id"),
                "chunk_id": item.get("chunk_id"),
                "title": str(item.get("title") or ""),
                "page": item.get("page"),
                "section": item.get("section"),
                "score": 0.0,
                "source_id": "",
                "query_matches": [],
                "is_prior_snapshot": True,
            }
        )
    return evidence


def filter_snapshot_for_ready_documents(
    evidence: Iterable[Mapping[str, Any]],
    ready_document_ids: Iterable[str],
) -> list[dict[str, Any]]:
    """Retain a cross-turn fact only while its source document remains ready."""

    ready_ids = {str(document_id) for document_id in ready_document_ids}
    return [dict(item) for item in evidence if str(item.get("document_id") or "") in ready_ids]


_LOCATOR = re.compile(
    r"(?:第?几|哪一?)\s*(?:页|行|列|张表|个表|个章节|一节|段|个段落|处)|"
    r"页码|原文|原句|出处|证据在哪|追溯|引文|来源在哪|"
    r"\b(?:which|what)\s+(?:page|table|row|column|section)|\b(?:quote|locate|where)\b",
    re.I,
)
_PRIOR = re.compile(
    r"刚才|前面|上(?:一轮|面|述|个回答)|你说|你提到|这(?:个|项|条|一|里|些|组|句|段)|该(?:数|结论)|"
    r"\b(?:this|these|that|those|it|your|previous|earlier|above)\b|[【\[]S\d+",
    re.I,
)
_SHORT_LOCATOR = re.compile(
    r"(?:请问|麻烦|能否|能|请)?(?:告诉我|指出|附上|给出|给我|提供|标注|引用|列出|说明)?"
    r"(?:原文|对应|具体|在|是|第|的|PDF|哪一?|几|个|张|文中|数值|论文|页码|出处|行|表|页|段|原句|[？?呢呀啊。！\s])+"
    r"|(?:which|what) (?:page|table|row|section)[ ?.!]*",
    re.I,
)


def locator_followup(text: str) -> bool:
    return bool(
        _LOCATOR.search(text)
        and (_PRIOR.search(text) or (len(text) <= 64 and _SHORT_LOCATOR.fullmatch(text)))
    )


def locator_topic(state: Mapping[str, Any]) -> str | None:
    """Resolve a deictic lookup only in the same authorized, single-file context.

    Use the previous user request for disambiguation. Neither old answer text
    nor a cached quote is evidence for the current turn.
    """
    question = state.get("original_question", "")
    targets = state.get("target_document_ids") or []
    if len(targets) != 1 or not locator_followup(question):
        return None
    refs = state.get("context_source_citations") or []
    if not refs or any(
        ref.get("source_type") != "document" or ref.get("document_id") != targets[0] for ref in refs
    ):
        return None
    prior = state.get("prior_document_evidence") or []
    if {item.get("document_id") for item in prior} != set(targets):
        return None
    messages = state.get("messages") or []
    if len(messages) < 2 or getattr(messages[-1], "type", None) != "ai":
        return None
    for msg in reversed(messages[:-1]):
        if getattr(msg, "type", None) != "human":
            continue
        content = getattr(msg, "content", "")
        if not isinstance(content, str) or not content.strip():
            return None
        if locator_followup(content):
            continue
        return " ".join(content.split())[:480]
    return None


def should_carry_document_snapshot(user_message: str) -> bool:
    """Only carry a previous document snapshot for an explicit verification action."""

    normalized = " ".join(user_message.casefold().split())
    explicit_continuation_signals = (
        "重新核验",
        "重新验证",
        "重新检索",
        "更新并验证",
        "更新资料",
        "对比上一轮",
        "与上一轮",
        "此前文档",
        "这篇论文",
        "该论文",
        "这篇文章",
        "该文章",
        "这份文档",
        "该文档",
        "previous answer",
        "previous document",
        "this paper",
        "the paper",
        "this document",
        "verify again",
        "revalidate",
        "compare with",
    )
    return locator_followup(normalized) or any(
        signal in normalized for signal in explicit_continuation_signals
    )
