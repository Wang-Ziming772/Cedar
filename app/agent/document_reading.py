"""Connect retriever chunks to the pinned parse used by the evidence drawer."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.state import EvidenceDict, RAGState
from app.db.models.source import EvidenceSpan
from app.retrieval.identifiers import identifiers
from app.verification.evidence_reader import _authorized_version, find_in_source
from app.verification.sources import SourceNotFoundError, digest, resolve_build

_CAP = 512
_SECTION = re.compile(r"(?:第\s*(\d+(?:\.\d+)*)\s*[节章]|(?:section|§)\s*(\d+(?:\.\d+)*))", re.I)


def match_ranges(content: str, spans: list[EvidenceSpan]) -> list[dict[str, Any]]:
    """A unique, ordered substring after whitespace folding. Never fuzzy-link a number."""
    needle = " ".join(content.split())
    if not needle:
        return []
    pieces = [" ".join(span.text.split()) for span in spans]
    body = " ".join(pieces)
    start = body.find(needle)
    if start < 0 or body.find(needle, start + 1) >= 0:
        return []
    end = start + len(needle)
    output = []
    cursor = 0
    for span, text in zip(spans, pieces, strict=True):
        left, right = max(0, start - cursor), min(end - cursor, len(text))
        cursor += len(text) + 1
        if left >= right:
            continue
        # Return offsets into the *unmodified* span, not into the normalized string.
        offsets = []
        for word in re.finditer(r"\S+", span.text):
            if offsets:
                offsets.append(word.start() - 1)
            offsets.extend(range(word.start(), word.end()))
        if not offsets:
            continue
        output.append(
            {
                "span_id": span.id,
                "start": offsets[left],
                "end": offsets[right - 1] + 1,
                "page": span.locator.get("page"),
                "bbox": span.locator.get("bbox"),
            }
        )
    return output if len(output) <= 32 else []


async def pin_chunks(
    db: AsyncSession,
    state: RAGState,
    items: Iterable[EvidenceDict],
) -> None:
    """One bounded read per document/page, no parsing, no model and no index writes."""
    if not state.get("user_id") or not state.get("partition_id"):
        return
    groups: dict[str, dict[int | None, list[EvidenceDict]]] = defaultdict(lambda: defaultdict(list))
    for item in items:
        doc = item.get("document_id")
        if (
            doc
            and item.get("content_sha256")
            and not item.get("span_id")
            and digest(item.get("content", "")) == item["content_sha256"]
        ):
            # Cleared when an authorized, pinned parse is available below.
            item["reading_coverage"] = {"issues": ["INDEX_TEXT_ONLY"]}
            groups[doc][item.get("page")].append(item)
    selected = state.get("selected_document_ids") or state.get("target_document_ids") or None
    for doc, pages in groups.items():
        try:
            version = await _authorized_version(
                db,
                state["partition_id"],
                doc,
                user_id=state["user_id"],
                knowledge_base_ids=state.get("knowledge_base_ids", []),
                document_ids=selected,
            )
        except SourceNotFoundError:
            continue
        if version.kind != "document" or version.document_id != doc or not version.original_path:
            continue
        build = await resolve_build(db, version)
        if build is None or build.status == "failed":
            continue
        for page, page_items in pages.items():
            stmt = select(EvidenceSpan).where(
                EvidenceSpan.source_version_id == version.id,
                EvidenceSpan.parse_build_id == build.id,
            )
            if page is not None:
                stmt = stmt.where(EvidenceSpan.locator["page"].as_integer() == page)
            spans = list(await db.scalars(stmt.order_by(EvidenceSpan.ordinal).limit(_CAP + 1)))
            by_id = {span.id: span for span in spans}
            for item in page_items:
                item["source_version_id"] = version.id
                item["parse_build_id"] = build.id
                item["reading_coverage"] = build.coverage or {}
                anchors = match_ranges(item["content"], spans) if len(spans) <= _CAP else []
                if anchors:
                    item["anchors"] = anchors
                    item["span_id"] = anchors[0]["span_id"]
                    section = by_id[item["span_id"]].section
                    if section:
                        item["section"] = section


def focus_request(question: str) -> tuple[str, str] | None:
    tables = [key[6:] for key in identifiers(question) if key.startswith("table ")]
    if len(tables) == 1:
        return "table", tables[0]
    if match := _SECTION.search(question):
        return "section", match[1] or match[2]
    if re.search(r"章节目录|章节结构|目录大纲|\btable of contents\b", question, re.I):
        return "outline", "*"
    return None


def span_item(span: EvidenceSpan, title: str, query: str, coverage: dict) -> EvidenceDict:
    return EvidenceDict(
        source_type="document",
        document_id=span.source_version_id,
        title=title,
        content=span.text,
        section=span.section,
        page=span.locator.get("page"),
        span_id=span.id,
        evidence_id=f"span:{span.id}",
        source_version_id=span.source_version_id,
        parse_build_id=span.parse_build_id,
        query_matches=[query],
        source_id="",
        reading_coverage=coverage,
        score=0.0,
    )


async def read_focus(db: AsyncSession, state: RAGState) -> list[EvidenceDict]:
    """Look up the named structure separately in each explicitly selected source."""
    query = state.get("original_question", "")
    request = focus_request(query)
    files = state.get("target_document_ids", [])
    if not request or not 1 <= len(files) <= 8 or not state.get("user_id"):
        return []
    results = []
    for target in dict.fromkeys(files):
        results.extend(await _read_structure(db, state, target, *request))
    return results


def remaining_files(
    files: list[str] | None,
    focused: list[EvidenceDict],
) -> list[str] | None:
    if not files or not focused:
        return files
    found = {item.get("document_id") for item in focused}
    return [doc for doc in files if doc not in found]


def merge_rounds(
    previous: list[EvidenceDict],
    current: list[EvidenceDict],
    snapshots: list[EvidenceDict],
    *,
    retained: list[EvidenceDict],
    limit: int,
) -> list[EvidenceDict]:
    """Refresh repeat hits without losing the new query matches or an earlier useful fact."""
    before = {
        e["evidence_id"]: e
        for e in previous
        if e.get("evidence_id") and not e.get("is_prior_snapshot")
    }
    result: list[EvidenceDict] = []
    seen = set()
    for item in current:
        key = item.get("evidence_id")
        if key and key in seen:
            continue
        old = before.get(key) if key else None
        if old:
            item = EvidenceDict(**item)
            item["query_matches"] = list(
                dict.fromkeys([*old.get("query_matches", []), *item.get("query_matches", [])])
            )
        result.append(item)
        if key:
            seen.add(key)
    # Preserve the complete fresh ranked list. Reserve two extra positions for
    # earlier evidence, preferring items that passed the last relevance check.
    cap = max(len(result), limit) + 2
    keep = [before[k] for e in retained if (k := e.get("evidence_id")) in before]
    for item in (*keep, *snapshots, *before.values()):
        if len(result) >= cap:
            break
        key = item.get("evidence_id")
        if key and key not in seen:
            result.append(item)
            seen.add(key)
    return result


def partial_support(relevant: list[EvidenceDict], quotes: list[str], targets: list[str]) -> bool:
    """Apply the same whitespace-only comparison as the source drawer.

    A PDF line break can become a space in a grader's extract. Never remove
    punctuation, join tokens or let a substring change a number or its sign.
    The actual content and citation offsets always refer to the original text.
    """
    for quote in quotes[:2]:
        phrase = " ".join(quote.split())
        if not 12 <= len(phrase) <= 240 or len(re.findall(r"\w", phrase)) < 6:
            continue
        for item in relevant:
            if item.get("source_type") != "document" or item.get("document_id") not in targets:
                continue
            body = " ".join(item.get("content", "").split())
            start = body.find(phrase)
            if start < 0 or body.find(phrase, start + 1) >= 0:
                continue
            end = start + len(phrase)
            if (
                phrase[0].isdigit()
                and start
                and (body[start - 1].isdigit() or body[start - 1] in "+−-.,")
            ):
                continue
            if phrase[-1].isdigit() and re.match(r"(?:\d|[.,]\d|[%‰])", body[end:]):
                continue
            return True
    return False


def blend_readings(
    focused: list[EvidenceDict],
    retrieved: list[EvidenceDict],
    limit: int = 8,
) -> list[EvidenceDict]:
    """Round-robin structural hits and fallback files. Bound the joint grade input."""
    if not focused:
        return retrieved
    groups: dict[str, list[EvidenceDict]] = defaultdict(list)
    for item in (*focused, *retrieved):
        groups[str(item["document_id"])].append(item)
    selected = []
    counts: dict[str, int] = defaultdict(int)
    for index in range(limit):
        for file, group in groups.items():
            if index < len(group) and len(selected) < limit:
                selected.append(group[index])
                counts[file] += 1
    for rank, item in enumerate(selected, 1):
        if not item.get("structure_rank"):
            continue
        item["structure_rank"] = rank
        key = str(item["document_id"])
        if len(groups[key]) > counts[key]:
            item["reading_coverage"] = {
                **(item.get("reading_coverage") or {}),
                "selection_truncated": True,
            }
    return selected


async def _read_structure(
    db: AsyncSession,
    state: RAGState,
    target: str,
    mode: str,
    key: str,
) -> list[EvidenceDict]:
    query = state["original_question"]
    try:
        result = await find_in_source(
            db,
            state["partition_id"],
            target,
            key,
            view=mode,
            user_id=state["user_id"],
            knowledge_base_ids=state["knowledge_base_ids"],
            document_ids=[target],
            limit=8,
        )
    except SourceNotFoundError:
        return []
    if not result.build or result.version.document_id != target:
        return []
    coverage = dict(result.build.coverage or {})
    if result.truncated:
        coverage["selection_truncated"] = True
    spans = list(result.spans)
    if spans and mode == "table" and len(spans) < 8:
        # Footnotes and experimental qualifiers often start on the next physical page.
        bounds = [spans[0].ordinal - 1, spans[-1].ordinal + 1]
        neighbors = await db.scalars(
            select(EvidenceSpan)
            .where(
                EvidenceSpan.source_version_id == result.version.id,
                EvidenceSpan.parse_build_id == result.build.id,
                EvidenceSpan.ordinal.in_(bounds),
            )
            .order_by(EvidenceSpan.ordinal.desc())
        )
        for neighbor in neighbors:
            if not neighbor.locator.get("table_id") and len(spans) < 8:
                spans.append(neighbor)
    items = []
    for rank, span in enumerate(spans, 1):
        item = span_item(span, result.version.original_name, query, coverage)
        item["structure_rank"] = rank
        items.append(item)
    return items
