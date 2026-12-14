"""Verify measured results against their pinned row and column headers."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from sqlalchemy import select

from app.agent.state import EvidenceDict, RAGState
from app.db.models.source import EvidenceSpan
from app.verification.comparison import Passage
from app.verification.evidence_reader import _authorized_version
from app.verification.facts import (
    Finding,
    Frame,
    extract_values,
    frame,
    is_measurement_axis,
    needs_semantics,
    normal,
    split_positions,
)
from app.verification.papers.cells import literal, norm, source_blank, text_of
from app.verification.papers.tables import matches_metrics, table_rows
from app.verification.sources import digest, resolve_build

if TYPE_CHECKING:
    from app.agent.claim_review import Claim

# A cell cannot prove comparative, causal or extraneous claims.
_EXTRA = re.compile(
    r"优于|超过|击败|仅限|最佳|最大|至少|至多|相差|最多|最低|最高|因为|因此|证明|显著|"
    r"未报告|不确定|无法|未能|未知|不清楚|可能|推断|大约|未找到|[<>≤≥]|"
    r"包含|包括|排除|加上|不计|不含|未计|不算|相对|仅|峰值|中位|分位|均值|平均|"
    r"(?<![a-z])(?:include[ds]?|exclude[ds]?|mean|median|average|peak|p\d{2,3})(?![a-z])|"
    r"(?<![a-z])(?:best|worse|better|only|than|beats?|most|least|unclear|unknown|"
    r"approximately|proves?|because|significant(?:ly)?)(?![a-z])",
    re.I,
)

# For a second measure the subject is implicit. Unknown prefixes may name
# another system or qualify the latency (e.g. end-to-end versus reranking).
_CONTINUATION = re.compile(
    r"^(?:(?:其|该(?:系统|方法|模型)的)\s*)?(?:(?:重排(?:序)?|rerank(?:ing)?)\s*)?"
    r"(?:时延|耗时|延迟|吞吐量?|准确率|召回率|latency\b|throughput\b|accuracy\b|"
    r"recall\b|precision\b|mrr\b|ndcg\b|f1\b|[pr](?=\s*[@-]\s*\d))",
    re.I | re.ASCII,
)


def _different_metrics(claim: Claim) -> list[Claim]:
    """Separate explicitly named measures on one model row, without sorting the values."""
    c = claim.facts
    cursor = 0
    parts = []
    for divider in re.finditer(r"[,，、]|(?<![a-z])and(?![a-z])|以及|$", claim.text, re.I):
        if divider[0] == "," and re.match(r"\d{3}(?!\d)", claim.text[divider.end() :]):
            continue
        text = claim.text[cursor : divider.start()].strip()
        clause = frame(text)
        if not clause.values:
            if not divider[0] and text:
                return []
            continue
        if parts and not _CONTINUATION.match(text):
            return []
        if len(clause.values) != 1 or len(clause.metrics) > 1 or len(clause.splits) > 1:
            return []
        if not (clause.metrics or clause.fields & {"latency", "speed", "accuracy", "recall"}):
            return []
        parts.append(clause)
        cursor = divider.end()
    if len(parts) < 2 or parts[0].objects != c.objects:
        return []
    if tuple(v for p in parts for v in p.values) != c.values:
        return []
    labels = {(p.metrics, p.fields - {"score"}) for p in parts}
    if len(labels) != len(parts):
        return []
    return [replace(claim, facts=replace(p, objects=c.objects, datasets=c.datasets)) for p in parts]


def _measurements(claim: Claim) -> list[Claim]:
    """Bind each value to its column from wording alone, before reading the table."""
    c = claim.facts
    if not (
        1 <= len(c.values) <= 3
        and (
            len(c.objects) <= 1
            or (
                len(c.objects) == 2
                and len(frame(re.sub(r"[(（][^()（）]+[)）]", "", claim.text)).objects) == 1
            )
        )
        and len(c.datasets) <= 1
        and 1 <= len(claim.source_ids) <= 3
        and not (c.trend or c.negative or c.universal or c.future or c.versions)
        and bool(
            c.metrics or c.splits or c.fields & {"score", "accuracy", "recall", "latency", "speed"}
        )
        and c.fields <= {"score", "accuracy", "recall", "latency", "speed"}
        and len(claim.text) <= 128
        and not _EXTRA.search(claim.text)
        and not needs_semantics(claim.text)
    ):
        return []
    if len(c.metrics) > 1 or (c.metrics and c.fields & {"latency", "speed"}):
        if len(c.values) < 2:
            return []
        return _different_metrics(claim)
    if len(c.values) == 1:
        return [claim] if len(c.splits) <= 1 else []
    body = normal(claim.text)
    if (
        len(c.splits) != len(c.values)
        or not c.objects
        or re.search(r"\bor\b|或者|二选一|范围|区间|分别高|分别低", body)
    ):
        return []
    labels = []
    for offset, label in split_positions(body):
        if not labels or label != labels[-1][1]:
            labels.append((offset, label))
    # An introductory list may repeat the actual column order before the
    # labelled values. Only peel it off when it is identical and value-free.
    n = len(c.values)
    if (
        len(labels) == 2 * n
        and [s for _, s in labels[:n]] == [s for _, s in labels[n:]]
        and not extract_values(body[: labels[n][0]])
    ):
        labels = labels[n:]
    if len(labels) != len(c.values) or extract_values(body[: labels[0][0]]):
        return []
    if not c.metrics and not all(
        re.match(r"[a-z\u4e00-\u9fff]+\s*[=:]\s*[-+]?\d", body[offset:]) for offset, _ in labels
    ):
        return []
    parts = [
        extract_values(body[offset : labels[i + 1][0] if i + 1 < len(labels) else None])
        for i, (offset, _) in enumerate(labels)
    ]
    if tuple(value for part in parts for value in part) != c.values:
        return []
    paired = all(len(part) == 1 for part in parts)
    ordered = len(parts[-1]) == len(labels) and re.search(r"分别|依次|\brespectively\b", body)
    if not (paired or ordered):
        return []
    return [
        replace(claim, facts=replace(c, values=(value,), splits=frozenset([label])))
        for (_, label), value in zip(labels, c.values, strict=True)
    ]


async def _read_table(db, state: RAGState, item: EvidenceDict) -> list[dict]:
    """The metric and model may be in adjacent spans but the value must be cited."""
    vid = item["source_version_id"]
    version = await _authorized_version(
        db,
        state["partition_id"],
        vid,
        user_id=state["user_id"],
        knowledge_base_ids=state.get("knowledge_base_ids", []),
        document_ids=state.get("selected_document_ids") or state.get("target_document_ids") or None,
    )
    if version.kind != "document" or version.document_id != item.get("document_id"):
        return []
    build = await resolve_build(db, version)
    if not build or build.id != item.get("parse_build_id") or build.status == "failed":
        return []
    cited = await db.get(EvidenceSpan, item["span_id"])
    if (
        not cited
        or cited.parse_build_id != build.id
        or cited.source_version_id != vid
        or digest(cited.text) != cited.sha256
    ):
        return []
    spans = [cited]
    loc = cited.locator
    if loc.get("page") and (
        loc.get("table_lines") or (item.get("chunk_id") and item.get("anchors"))
    ):
        # The first anchored block may be a paragraph above a table. Restrict
        # sibling headers to tables actually intersecting this cited chunk.
        locations = {a.get("span_id") for a in item.get("anchors", [])[:32]} | {cited.id}
        page = list(
            await db.scalars(
                select(EvidenceSpan)
                .where(
                    EvidenceSpan.source_version_id == vid,
                    EvidenceSpan.parse_build_id == build.id,
                    EvidenceSpan.locator["page"].as_integer() == loc["page"],
                )
                .order_by(EvidenceSpan.ordinal)
                .limit(201)
            )
        )
        tables = {
            s.locator["table_id"]
            for s in page
            if s.id in locations and s.locator.get("table_id") and s.locator.get("table_lines")
        }
        if tables:
            if len(page) > 200:
                return []
            spans = [s for s in page if s.locator.get("table_id") in tables]
        elif not loc.get("cell_ranges") and "|" not in cited.text and "\t" not in cited.text:
            return []
    elif not loc.get("cell_ranges") and "|" not in cited.text and "\t" not in cited.text:
        return []
    if len(spans) > 40 or sum(len(s.text) for s in spans) > 26000:
        return []
    if any(digest(s.text) != s.sha256 for s in spans):
        return []
    passages = [
        Passage(s.id, "paper", vid, s.text, s.section or "", s.ordinal, s.locator) for s in spans
    ]
    blanks = []
    rows, count = table_rows(passages, "", [], limit=129, blanks=blanks)
    return rows + blanks if count + len(blanks) <= 128 else []


def _reference(row: dict, name: str) -> dict | None:
    ids = row["cells"][name]["ref_ids"]
    return next((ref for ref in row["evidence"] if ref["id"] in ids), None)


def _in_citation(item: EvidenceDict, ref: dict) -> bool:
    if item.get("chunk_id"):
        return digest(item.get("content", "")) == item.get("content_sha256") and any(
            a["span_id"] == ref["span_id"] and a["start"] <= ref["start"] and a["end"] >= ref["end"]
            for a in item.get("anchors", [])
        )
    return (
        item.get("span_id") == ref["span_id"]
        and item["content"][ref["start"] : ref["end"]] == ref["excerpt"]
    )


def _links(row: dict, key: str, item: EvidenceDict) -> list[dict]:
    links = {}
    for field in ("value", "model", "split", "metric", "k", "dataset", "conditions", "unit"):
        ref = _reference(row, field)
        if ref:
            if ref["id"] in links:
                continue
            links[ref["id"]] = {
                "source_id": key,
                "source_type": "document",
                "span_id": ref["span_id"],
                "source_version_id": row["source_version_id"],
                "document_id": item["document_id"],
                "parse_build_id": item["parse_build_id"],
                "title": item.get("title", ""),
                "page": ref["location"].get("page"),
                "quote": ref["excerpt"],
                "start": ref["start"],
                "end": ref["end"],
                "offset_base": "span",
                "field": field,
            }
    return list(links.values())


_QUALIFIER = r"\([^()]{1,90}\)|\[\d{1,6}\]"


def _may_name_variant(claim: Claim) -> bool:
    c = claim.facts
    return bool(
        len(claim.text) <= 128
        and 1 <= len(claim.source_ids) <= 3
        and c.values
        and (c.metrics or c.splits or c.fields)
        and re.search(_QUALIFIER, normal(claim.text))
        and not _EXTRA.search(claim.text)
        and not needs_semantics(claim.text)
    )


def _bind_variant(claim: Claim, rows: list[dict]) -> tuple[Claim, list[dict]] | Finding:
    """A citation year or training label can belong to the row, not a score or split.

    Only remove a qualifier if it is printed in the actual model cell. Keep the
    rest of the statement, including its column labels and all measured values.
    """
    if not rows or not _may_name_variant(claim):
        return claim, rows
    body = normal(claim.text)
    names = {normal(text_of(row, "model")) for row in rows}
    exact = {}
    variants = set()
    for name in names:
        base = re.sub(rf"\s*(?:{_QUALIFIER})$", "", name).removeprefix("+ ")
        if not base or len(base) > len(body):
            continue
        pattern = rf"(?<![a-z0-9.+_-]){re.escape(base)}\s*({_QUALIFIER})"
        for match in re.finditer(pattern, body):
            suffix = match[1]
            rest = body[match.end() :]
            adjacent = re.match(r"[a-z0-9_@-]+", rest)
            if adjacent and not is_measurement_axis(adjacent[0]):
                return Finding("insufficient", "different_conditions", True)
            if name.removeprefix("+ ") in {base + suffix, base + " " + suffix}:
                exact[name] = match.span(1)
            if not is_measurement_axis(suffix[1:-1]):
                variants.add(match.span(1))
    if len(exact) > 1 or len(variants) > 1:
        return Finding("insufficient", "ambiguous_row", True)
    if exact:
        name, (start, end) = next(iter(exact.items()))
        bound = claim.for_measurement(body[:start] + " " + body[end:])
        return bound, [row for row in rows if normal(text_of(row, "model")) == name]
    if variants:
        return Finding("insufficient", "different_conditions", True)
    return claim, rows


@dataclass(frozen=True)
class CellProof:
    finding: Finding
    references: list[dict]
    facts: Frame


def assess_cells(claim: Claim, item: EvidenceDict, rows: list[dict]) -> CellProof | None:
    """Resolve by axes before testing the value, never by the number alone."""
    bound = _bind_variant(claim, rows)
    if isinstance(bound, Finding):
        return CellProof(bound, [], claim.facts)
    claim, rows = bound
    result = _assess_bound(claim, item, rows)
    if result:
        finding, references = result
        return CellProof(finding, references, claim.facts)
    return None


def _assess_bound(claim: Claim, item: EvidenceDict, rows: list[dict]):
    observations = _measurements(claim)
    if not observations:
        return None
    if len(observations) == 1:
        return _assess_one(observations[0], item, rows)
    results = [_assess_one(observation, item, rows) for observation in observations]
    if any(not result for result in results):
        return None
    refs = {}
    model_locations = set()
    for _, links in results:
        for ref in links:
            where = ref["span_id"], ref["start"], ref["end"]
            refs[where] = ref
            if ref["field"] == "model":
                model_locations.add(where)
    # Rows with the same model label can refer to different experiments.
    if len(model_locations) != 1:
        return Finding("insufficient", "ambiguous_row", True), []
    for status in ("conflict", "insufficient", "supported"):
        for finding, _ in results:
            if finding.status == status:
                return finding, list(refs.values())
    return None


_AXIS_ORDER = (
    "different_objects",
    "different_conditions",
    "different_table",
    "unconfirmed_table",
    "different_metrics",
    "different_splits",
    "different_datasets",
    "different_field",
)


def _assess_one(claim: Claim, item: EvidenceDict, rows: list[dict]):
    c = claim.facts
    candidates = []
    mismatched = []
    table_ids = set(
        re.findall(r"(?:\btable|表格?)\s*([0-9]+[a-z]?)(?![a-z0-9.])", normal(claim.text))
    )
    explicit_conditions = {
        normal(condition)
        for row in rows
        if (condition := text_of(row, "conditions"))
        and literal("conditions", condition, claim.text)
    }
    for row in rows:
        ref = _reference(row, "value")
        if not ref or not _in_citation(item, ref):
            continue
        full_name = text_of(row, "model")
        model = re.sub(r"\s*[\[(].*", "", normal(full_name)).removeprefix("+ ")
        subject = frame(model).objects
        if len(c.objects) > 1:
            if frame(full_name).objects != c.objects or not literal("model", full_name, claim.text):
                continue
        else:
            name = norm(model).rstrip("†‡⋆")
            if c.objects and c.objects != (subject or {name}):
                continue
            if not name or len(name) > 128 or (not c.objects and len(name) < 3):
                continue
            # Family recognition alone would equate e.g. Tiny-BM25 and Fast-BM25.
            # Allow spelling variants (BERT Base, BERT-base, BERTbase) only at
            # complete name boundaries. Do not use the score to select a variant.
            word = r"[\s_‐‑–-]*".join(re.escape(ch) for ch in name)
            if not re.search(
                rf"(?<![a-z0-9._+-]){word}(?![a-z0-9_]|[.+-][a-z0-9])", normal(claim.text)
            ):
                if subject and subject == c.objects:
                    mismatched.append(("different_objects", row))
                continue
        setting = normal(text_of(row, "conditions"))
        if setting or explicit_conditions:
            if not explicit_conditions or len(explicit_conditions) > 1:
                return Finding("insufficient", "ambiguous_row", True), []
            if {setting} != explicit_conditions:
                mismatched.append(("different_conditions", row))
                continue
        if table_ids:
            table_id = str(ref["location"].get("table_id") or "").casefold()
            if table_id and {table_id} != table_ids:
                mismatched.append(("different_table", row))
                continue
            if not table_id:
                mismatched.append(("unconfirmed_table", row))
                continue
        if c.metrics and not matches_metrics(row, list(c.metrics)):
            mismatched.append(("different_metrics", row))
            continue
        other = frame(text_of(row, "split") + " " + text_of(row, "dataset"))
        if c.splits and other.splits != c.splits:
            mismatched.append(("different_splits", row))
            continue
        if c.datasets and c.datasets != other.datasets:
            mismatched.append(("different_datasets", row))
            continue
        if any(field not in frame(text_of(row, "metric")).fields for field in c.fields - {"score"}):
            mismatched.append(("different_field", row))
            continue
        candidates.append(row)
    key = claim.source_ids[0]
    if not candidates:
        if mismatched:
            # Explain the first failed condition on the row that matched the
            # longest prefix of axes. A Dev column must not hide a closer Eval
            # column whose dataset is the actual reason for rejecting it.
            reason, row = max(mismatched, key=lambda entry: _AXIS_ORDER.index(entry[0]))
            return Finding("insufficient", reason, True), _links(row, key, item)
        return None
    if len(candidates) != 1:
        return Finding("insufficient", "ambiguous_row", True), []
    row = candidates[0]
    if source_blank(row):
        return Finding("insufficient", "source_blank", True), _links(row, key, item)
    unit = text_of(row, "unit")
    if unit == "原表分值":
        unit = ""
    measured = extract_values(text_of(row, "value") + unit)
    if len(measured) != 1:
        return None
    if not unit and re.search(r"百分比|百分数|百分点|\bpercent(?:ages?)?\b", claim.text, re.I):
        finding = Finding("insufficient", "unconfirmed_unit", True)
    elif measured[0].dimension != c.values[0].dimension:
        finding = Finding("insufficient", "unit", True)
    elif measured[0].value != c.values[0].value:
        finding = Finding("conflict", "value", True)
    else:
        finding = Finding("supported", "table_cell", True)
    return finding, _links(row, key, item)


async def table_proofs(state: RAGState, sessions, claims: list[Claim]) -> dict[int, CellProof]:
    if not sessions or not state.get("user_id") or not state.get("partition_id"):
        return {}
    sources = {f"S{i}": item for i, item in enumerate(state.get("relevant_evidence", []), 1)}
    proofs = {}
    rows = {}
    async with sessions() as db:
        for i, claim in enumerate(claims):
            if not (_measurements(claim) or _may_name_variant(claim)):
                continue
            cited = [sources.get(k) for k in claim.source_ids]
            if any(
                not item
                or item.get("source_type") != "document"
                or not (item.get("span_id") and item.get("source_version_id"))
                for item in cited
            ):
                continue
            if (
                len({(item["source_version_id"], item.get("parse_build_id")) for item in cited})
                != 1
            ):
                continue
            if len(set(rows) | set(claim.source_ids)) > 6:
                continue
            matches = []
            for key, item in zip(claim.source_ids, cited, strict=True):
                if key not in rows:
                    rows[key] = await _read_table(db, state, item)
                result = assess_cells(replace(claim, source_ids=(key,)), item, rows[key])
                if result:
                    matches.append(result)
            if not matches:
                continue
            # An additional header or overlapping span is fine. Two distinct
            # value locations or incompatible verdicts are not interchangeable.
            locations = {
                frozenset(
                    (r["span_id"], r["start"], r["end"])
                    for r in proof.references
                    if r["field"] == "value"
                )
                for proof in matches
            }
            if len(locations) > 1 or len({m.finding.status for m in matches}) > 1:
                proofs[i] = CellProof(
                    Finding("insufficient", "ambiguous_row", True), [], claim.facts
                )
            else:
                proofs[i] = matches[0]
    return proofs
