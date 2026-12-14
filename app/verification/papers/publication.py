"""Authoritative materialization and revision handling for experiment reports."""

from __future__ import annotations

import copy
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import InvalidRequestError
from app.db.models.source import EvidenceSpan
from app.db.models.verification import VerificationRun
from app.verification.access import resolve_sources, selected_versions
from app.verification.comparison import Passage
from app.verification.contracts import RowEdit
from app.verification.papers.cells import (
    FIELDS,
    Quote,
    manual,
    missing,
    source_blank,
    stable_id,
    validate_row,
)
from app.verification.papers.comparability import refresh
from app.verification.sources import digest


def apply_edit(row: dict, edit: RowEdit) -> None:
    if edit.model_fields_set - {"id", "cells", "notes"}:
        raise InvalidRequestError("论文修订仅接受单元格和备注。")
    if edit.notes is not None:
        row["notes"] = edit.notes
    for field, value in (edit.cells or {}).items():
        if row["cells"][field]["value"] == value:
            continue
        row["cells"][field] = manual(value)
        # Clear dependent conventions and exclude the row from calculations until rechecked.
        for dependent in {"metric": ("direction", "k"), "value": ("unit",)}.get(field, ()):
            cell = row["cells"][dependent]
            if cell["origin"] == "inference" or (dependent == "k" and cell["origin"] == "excerpt"):
                row["cells"][dependent] = missing("dependency_changed")
        row.pop("recheck", None)
    validate_row(row)


def _trusted_reference(span: EvidenceSpan, proposed: dict, role: str = "paper") -> dict | None:
    a, b = proposed.get("start"), proposed.get("end")
    if type(a) is not int or type(b) is not int or not 0 <= a < b <= len(span.text):
        return None
    if (
        proposed.get("role") != role
        or proposed.get("source_version_id") != span.source_version_id
        or span.text[a:b] != proposed.get("excerpt")
        or not span.text[a:b].strip()
    ):
        return None
    p = Passage(
        span.id,
        role,
        span.source_version_id,
        span.text,
        span.section or "",
        span.ordinal,
        span.locator,
    )
    box = next(
        (
            tuple(rect)
            for left, right, *rect in span.locator.get("table_lines", [])
            if left == a and right == b
        ),
        (),
    )
    ref = Quote(p, a, b, box).ref()
    if proposed.get("id") != ref["id"]:
        return None
    return {**ref, "parse_build_id": span.parse_build_id}


def _aligned(row: dict, refs: dict, spans: dict) -> bool:
    """A matching number elsewhere on a page must not validate a different cell."""
    values = row["cells"]["value"]["ref_ids"]
    names = row["cells"]["model"]["ref_ids"]
    if not values or not names or values[0] not in refs or names[0] not in refs:
        return False
    value, name = refs[values[0]], refs[names[0]]
    if row["basis"] == "extraction":
        return value["id"] == name["id"]
    if row["basis"] != "table":
        return False
    table = row.get("table") or {}
    if row["anchor"] != stable_id(
        row["source_version_id"],
        value["span_id"],
        value["start"],
        table.get("id"),
        table.get("column"),
    ):
        return False
    loc = value["location"]
    if value.get("bbox") and name.get("bbox"):
        a, b = value["bbox"], name["bbox"]
        gap = abs((a[1] + a[3]) - (b[1] + b[3])) / 2
        return (
            bool(loc.get("table_id"))
            and loc["table_id"] == name["location"].get("table_id")
            and loc.get("page") == name["location"].get("page")
            and gap <= 0.4 * max(a[3] - a[1], b[3] - b[1])
            and a[0] > b[0]
        )
    if value["span_id"] != name["span_id"]:
        return False
    body = spans[value["span_id"]].text
    return body.count("\n", 0, value["start"]) == body.count("\n", 0, name["start"])


async def prepare_paper_evidence(
    db: AsyncSession,
    run: VerificationRun,
    report: dict,
) -> tuple[dict, list[str], bool]:
    value = copy.deepcopy(report)
    selected = selected_versions(run.inputs)
    if value.get("kind") != "paper_comparison" or [
        s["source_version_id"] for s in value.get("sources", [])
    ] != list(selected):
        raise InvalidRequestError("实验报告的来源与所选论文不一致。")
    versions = set(selected)
    versions.update(x["source_version_id"] for x in value.get("external", []))
    metadata = {
        v.id: v
        for v in await resolve_sources(
            db,
            run.partition_id,
            versions,
            user_id=run.created_by,
        )
    }
    for source in value["sources"]:
        vid = source["source_version_id"]
        version = metadata[vid]
        source.update(
            label=version.label,
            filename=version.original_name,
            sha256=version.sha256,
            build_id=run.inputs["source_builds"].get(vid),
        )
        if version.kind == "web":
            source["url"] = version.final_url or version.requested_url
        else:
            source.pop("url", None)
    ids = {e["span_id"] for r in value["rows"] for e in r.get("evidence", [])}
    spans: dict[str, Any] = {}
    if ids:
        spans = {
            s.id: s
            for s in await db.scalars(
                select(EvidenceSpan).where(
                    EvidenceSpan.source_version_id.in_(selected),
                    EvidenceSpan.id.in_(ids),
                )
            )
        }
    seen = set()
    for row in value["rows"]:
        vid = row["source_version_id"]
        if (
            vid not in selected
            or not row["id"]
            or row["id"] in seen
            or set(row["cells"]) != set(FIELDS)
        ):
            raise InvalidRequestError("实验记录与冻结来源不一致。")
        seen.add(row["id"])
        checked = {}
        for proposed in row["evidence"]:
            span = spans.get(proposed["span_id"])
            if (
                not span
                or span.sha256 != digest(span.text)
                or span.source_version_id != vid
                or proposed["source_version_id"] != vid
                or span.parse_build_id != run.inputs["source_builds"].get(vid)
            ):
                continue
            if ref := _trusted_reference(span, proposed):
                checked[ref["id"]] = ref
        row["evidence"] = list(checked.values())
        if (row["cells"]["value"]["status"] == "supported" or source_blank(row)) and (
            row["cells"]["model"]["origin"] != "manual" and not _aligned(row, checked, spans)
        ):
            row["cells"]["value"] = missing("invalid_evidence")
        validate_row(row)
    if {r["source_version_id"] for r in value["rows"]} != set(selected):
        raise InvalidRequestError("每篇论文均须返回结果或显式缺项。")
    hashes = {metadata[vid].sha256 for vid in selected}
    for item in value.get("external", []):
        version = metadata[item["source_version_id"]]
        if version.kind != "web" or version.sha256 in hashes:
            raise InvalidRequestError("扩展阅读必须引用独立公开快照。")
        hashes.add(version.sha256)
        item.update(
            role="external",
            url=version.final_url or version.requested_url,
            sha256=version.sha256,
            label=version.label,
            filename=version.original_name,
        )
        preview = item.pop("preview", None)
        item.pop("page", None)
        span = await db.get(EvidenceSpan, preview["span_id"]) if preview else None
        if (
            span
            and span.sha256 == digest(span.text)
            and span.source_version_id == version.id
            and span.parse_build_id == item.get("build_id")
            and (ref := _trusted_reference(span, preview, "external"))
        ):
            item["preview"] = ref
            item["page"] = ref["location"].get("page")
        else:
            item["matched"] = False
            warning = f"{version.label} · 扩展阅读原文未通过校验，已隐藏预览。"
            for key in ("external_gaps", "reading_gaps"):
                if warning not in value.setdefault(key, []):
                    value[key].append(warning)
    refresh(value)
    return value, sorted(versions), bool(value["unresolved"])
