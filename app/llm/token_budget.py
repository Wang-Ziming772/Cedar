"""Token budget — approximate counting and evidence-to-context fitting.

- count_tokens: conservative CJK-aware approximation (fast, no network call).
- fit_evidence_within_budget: fill from highest-ranked down respecting limits.
- build_context_block: wrap evidence in <source> XML tags with sequential IDs.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from html import escape
from typing import Any, TypeVar
from urllib.parse import urlparse

from app.core.config import settings

EvidenceT = TypeVar("EvidenceT", bound=Mapping[str, Any])


def _label(value: object) -> str:
    return " ".join(str(value or "").split())[:120]


def source_location(item: Mapping[str, Any]) -> dict[str, str]:
    """Keep page and visible labels in sync between grading and generation."""
    location = {}
    page = item.get("page")
    if type(page) is int and page > 0:
        location["page"] = str(page)
    if item.get("source_type", "document") == "document":
        title = str(item.get("title") or "").replace("\\", "/").rsplit("/", 1)[-1]
        if name := _label(title):
            location["file"] = name
        if section := _label(item.get("section")):
            location["section"] = section
    return location


def document_heading(item: Mapping[str, Any]) -> str:
    location = source_location(item)
    name = location.pop("file", "Untitled")
    if "page" in location:
        name += " | PDF page: " + location["page"]
    if "section" in location:
        name += " | Section: " + location["section"]
    return name


def _block(item: Mapping[str, Any], index: int) -> str:
    kind = "web" if item.get("source_type") == "web" else "document"
    location = "".join(
        f' {name}="{escape(value)}"' for name, value in source_location(item).items()
    )
    return (
        f'<source id="S{index}" type="{kind}"{location}>\n'
        f'{item.get("content", "")}\n</source>'
    )


class TokenBudget:
    """Approximate token counting and evidence-to-context fitting.

    Uses a character-based approximation with CJK characters counted separately,
    so it runs instantly without any API call while remaining conservative.
    """

    @staticmethod
    def count_tokens(text: str) -> int:
        """Approximate DeepSeek tokens, treating CJK text as roughly one token/char."""
        if not text:
            return 0
        cjk_count = sum(
            1
            for char in text
            if (
                "\u3400" <= char <= "\u9fff"
                or "\u3040" <= char <= "\u30ff"
                or "\uac00" <= char <= "\ud7af"
            )
        )
        non_cjk_count = len(text) - cjk_count
        estimate = cjk_count + non_cjk_count / 3.5
        return max(1, int(estimate * settings.token_estimate_safety_factor))

    @classmethod
    def fit_evidence_within_budget(
        cls,
        question: str,
        ranked_evidence: Sequence[EvidenceT],
        system_prompt: str,
        *,
        max_context_tokens: int | None = None,
        max_chunks_per_document: int | None = None,
        minimum_document_ratio: float | None = None,
        minimum_web_items: int = 0,
        target_document_ids: Sequence[str] = (),
    ) -> tuple[list[EvidenceT], int]:
        """Fill context from highest-ranked evidence down, respecting all limits.

        Args:
            question: The standalone question (counts toward budget).
            system_prompt: The answer-generation system prompt (counts toward budget).
            ranked_evidence: List of evidence dicts, each with at minimum:
                {"content": str, "source_type": "document"|"web", "document_id": str|None,
                 "url": str|None, "score": float}

        Returns:
            (selected_evidence, total_tokens_used) — selected in order of ranking.

        Rules:
          - Configured per-document chunk cap; callers can raise this for
            a coverage-oriented summary.
          - Configured per-webpage and per-domain chunk caps.
          - Mixed-source mode: configurable minimum document share of context tokens.
          - Total tokens do not exceed the supplied context budget.
        """
        max_budget = max_context_tokens or settings.max_context_tokens
        document_chunk_limit = (
            max_chunks_per_document
            if max_chunks_per_document is not None
            else settings.max_chunks_per_document
        )

        # Reserve tokens for question and system prompt
        overhead_tokens = cls.count_tokens(question) + cls.count_tokens(system_prompt)
        available_budget = max(0, max_budget - overhead_tokens)

        if available_budget <= 0:
            return [], 0

        # Separate document and web evidence
        doc_evidence = [e for e in ranked_evidence if e.get("source_type") == "document"]
        web_evidence = [e for e in ranked_evidence if e.get("source_type") == "web"]
        # The fused list has already passed a per-query output budget. Applying
        # the older unranked cap here a second time loses valid single-paper facts.
        if max_chunks_per_document is None and any(
            item.get("rrf_rank") or item.get("rerank_rank") or item.get("structure_rank")
            for item in doc_evidence
        ):
            document_chunk_limit = max(document_chunk_limit, settings.rerank_top_n)
        # Give each selected paper a chance at the remaining token budget.
        # Restore the original ordering afterwards to keep citation numbers stable.
        reserved: list[EvidenceT] = []
        remaining: list[EvidenceT] = []
        wanted = set(target_document_ids)
        original_positions = {id(item): n for n, item in enumerate(ranked_evidence)}
        for item in ranked_evidence:
            key = item.get("document_id")
            if key and key in wanted:
                reserved.append(item)
                wanted.remove(key)
            else:
                remaining.append(item)

        # Track per-source limits
        doc_counts: dict[str, int] = {}  # document_id → chunk count
        neighbors: set[str] = set()
        domain_counts: dict[str, int] = {}  # domain → chunk count
        web_page_counts: dict[tuple[str, int | None], int] = {}
        selected: list[EvidenceT] = []
        total_tokens = 0
        doc_tokens = 0
        web_tokens = 0

        # First pass: fill from all evidence in rank order, tracking doc/web split
        # We fill doc evidence to at least 50% in hybrid mode
        doc_selected: list[tuple[EvidenceT, int]] = []
        web_selected: list[tuple[EvidenceT, int]] = []

        for evidence in reserved + remaining:
            index = len(doc_selected) + len(web_selected) + 1
            chunk_tokens = cls.count_tokens(_block(evidence, index) + "\n\n")
            source_type = evidence.get("source_type", "document")

            # Skip if adding would exceed total budget
            if total_tokens + chunk_tokens > available_budget:
                continue

            # Per-source checks
            if source_type == "document":
                doc_id = evidence.get("document_id", "unknown")
                # Keep one adjacent explanation outside the default relevance
                # quota. Explicit per-file limits and the total token cap still win.
                if max_chunks_per_document is None and evidence.get("structure_neighbor"):
                    if doc_id in neighbors:
                        continue
                    neighbors.add(doc_id)
                else:
                    if doc_counts.get(doc_id, 0) >= document_chunk_limit:
                        continue
                    doc_counts[doc_id] = doc_counts.get(doc_id, 0) + 1
                doc_selected.append((evidence, chunk_tokens))
                doc_tokens += chunk_tokens
            else:
                url = evidence.get("url", "")
                domain = urlparse(url).hostname or "unknown"

                # Each physical PDF page has its own cap within the domain's limit.
                page = evidence.get("page") if evidence.get("span_id") else None
                page_key = (url, page)
                if web_page_counts.get(page_key, 0) >= settings.max_chunks_per_webpage:
                    continue

                # Domain chunk limit
                if domain_counts.get(domain, 0) >= settings.max_chunks_per_web_domain:
                    continue

                web_selected.append((evidence, chunk_tokens))
                domain_counts[domain] = domain_counts.get(domain, 0) + 1
                web_page_counts[page_key] = web_page_counts.get(page_key, 0) + 1
                web_tokens += chunk_tokens

            total_tokens += chunk_tokens

        # Hybrid mode: enforce the configured minimum document share.
        minimum_doc_ratio = (
            settings.hybrid_min_document_token_ratio
            if minimum_document_ratio is None
            else minimum_document_ratio
        )
        if doc_evidence and web_evidence and minimum_doc_ratio > 0:
            # Remove lowest-ranked web evidence until the configured document share holds.
            while (
                len(web_selected) > minimum_web_items
                and total_tokens > 0
                and doc_tokens / total_tokens < minimum_doc_ratio
            ):
                _removed_ev, removed_tokens = web_selected.pop()
                web_tokens -= removed_tokens
                total_tokens -= removed_tokens

        # Build final selected list (docs first, then web, preserving original rank)
        doc_selected.sort(key=lambda pair: original_positions[id(pair[0])])
        selected = [ev for ev, _ in doc_selected] + [ev for ev, _ in web_selected]

        return selected, total_tokens

    @staticmethod
    def build_context_block(evidence: Sequence[Mapping[str, Any]]) -> str:
        """Wrap each evidence piece in <source> XML tags with sequential IDs.

        Assigns S1, S2, S3, ... as source IDs.
        Each source tag has an id attribute and a type attribute (document|web).

        Args:
            evidence: List of evidence dicts with keys: content, source_type.

        Returns:
            A single string with all sources wrapped in XML tags.
        """
        if not evidence:
            return ""

        return "\n\n".join(_block(ev, i) for i, ev in enumerate(evidence, start=1))
