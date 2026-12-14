"""Reviewable experiment exports. Use explicit provenance for every populated cell."""

from __future__ import annotations

import csv
import io
from urllib.parse import urlencode

from app.verification.artifacts import _markdown, _safe_cell
from app.verification.papers.cells import FIELDS

_STATUS = {
    "supported": "有支持",
    "insufficient": "证据不足",
    "unverified": "待复查",
    "unchecked": "未核查",
    "conflict": "证据冲突",
    "incomparable": "条件不同",
    "comparable": "可计算",
    "discrepancy": "数值分歧，口径待核",
    "agreement": "同值",
}
_ORIGIN = {"excerpt": "原文", "inference": "指标惯例", "manual": "人工修改", "unknown": "缺失"}


def _comparison(p: dict, names: dict[str, str]) -> str:
    parts = [f"{names[p['left']]} → {names[p['right']]}  {_STATUS[p['status']]}"]
    if formula := p.get("calculation"):
        a, b = formula["operands"]
        parts.append(f"{b['value']} − {a['value']} = {formula['value']} {formula['unit']}")
    for key, label in (
        ("different", "不同项"),
        ("missing", "缺证项"),
        ("shared_only", "仅同表同列，未单列"),
    ):
        if values := p[key]:
            parts.append(label + " " + "、".join(FIELDS[k] for k in values))
    return " · ".join(parts)


def _location(e: dict, number: str) -> str:
    table = e["location"].get("table_id")
    where = e["display_location"] + (f" · 表 {table}" if table else "")
    return f"{number} · {where} · {e['span_id']} [{e['start']},{e['end']}) " + e["excerpt"].replace(
        "\n", " "
    )


def export_papers(report: dict, fmt: str, report_url: str | None) -> str:
    rows = report["rows"]
    names = {row["id"]: f"R{i}" for i, row in enumerate(rows, 1)}
    sources = {s["source_version_id"]: s for s in report["sources"]}
    nums = {}
    evidence = {}
    for row in rows:
        for ref in row["evidence"]:
            nums.setdefault(ref["id"], f"E{len(nums) + 1}")
            evidence[ref["id"]] = ref
    url = report_url or ""
    if fmt == "csv":
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(
            [
                "artifact_id",
                "revision",
                "title",
                "goal",
                "quality",
                "row_id",
                "source",
                "source_version_id",
                "source_url",
                "parse_build_id",
                "sha256",
                "row_status",
                *FIELDS,
                "notes",
                "gaps",
                "cell_provenance",
                "evidence",
                "comparisons",
                "reading_gaps",
                "related_sources",
                "row_url",
            ]
        )
        for row in rows:
            source = sources[row["source_version_id"]]
            provenance = {
                key: {k: cell[k] for k in ("origin", "status", "ref_ids", "reason")}
                for key, cell in row["cells"].items()
            }
            pairs = [_comparison(p, names) for p in report["comparisons"] if p["left"] == row["id"]]
            values = [
                report["artifact_id"],
                report["revision"],
                report["title"],
                report["goal"],
                report["quality"],
                names[row["id"]],
                source["label"],
                row["source_version_id"],
                source.get("url", ""),
                source["build_id"],
                source["sha256"],
                row["status"],
                *(row["cells"][key]["value"] for key in FIELDS),
                row["notes"],
                row["gaps"],
                provenance,
                {e["id"]: _location(e, nums[e["id"]]) for e in row["evidence"]},
                "\n".join(pairs),
                report["reading_gaps"],
                [e["url"] for e in report.get("external", [])],
                url + "&" + urlencode({"row": row["id"]}) if url else "",
            ]
            writer.writerow(_safe_cell(v) for v in values)
        return "\ufeff" + stream.getvalue()

    lines = [
        "# " + _markdown(report["title"]),
        "",
        f"修订 {report['revision']} · {_markdown(report['quality'])} · {_markdown(report['goal'])}",
        "",
        _markdown(report["summary"]),
        "",
    ]
    if url:
        lines.extend([f"[打开本次修订](<{url}>)", ""])
    headers = ["行", "论文", *FIELDS.values(), "备注"]
    lines.extend(["| " + " | ".join(headers) + " |", "|" + " --- |" * len(headers)])
    for row in rows:
        source = sources[row["source_version_id"]]
        display = [names[row["id"]], source["label"]]
        for key in FIELDS:
            c = row["cells"][key]
            value = c["value"] or "—"
            state = _STATUS[c["status"]]
            origin = _ORIGIN[c["origin"]]
            refs = " ".join(nums[ref] for ref in c["ref_ids"])
            if c.get("reason") == "source_blank":
                display.append(f"— (原表未给数值 {refs})")
            else:
                display.append(
                    f"{value} ({origin} · {state} {refs})" if c["value"] else f"— ({state})"
                )
        display.append(row["notes"])
        lines.append("| " + " | ".join(_markdown(x) for x in display) + " |")
    lines.extend(["", "## 可比性与计算", ""])
    for pair in report["comparisons"]:
        lines.append("- " + _markdown(_comparison(pair, names)))
    if report["unresolved"]:
        lines.extend(["", "## 已读范围与缺口", ""])
        lines.extend("- " + _markdown(gap) for gap in report["unresolved"])
    lines.extend(["", "## 来源与原文", ""])
    for vid, source in sources.items():
        lines.extend(
            [
                "### " + _markdown(source["label"]),
                "",
                _markdown(
                    f"{source['filename']} · {vid} · {source['build_id']} "
                    f"· SHA-256 {source['sha256']}"
                ),
                "",
            ]
        )
        if source.get("url"):
            lines.extend([_markdown(source["url"]), ""])
        for key, ref in evidence.items():
            if ref["source_version_id"] == vid:
                lines.append("- " + _markdown(_location(ref, nums[key])))
        lines.append("")
    if report.get("external"):
        lines.extend(["## 独立扩展阅读", ""])
        for item in report["external"]:
            title = item["label"] + " · " + item["url"]
            if item.get("page"):
                title += f" · 第 {item['page']} 页"
            if item.get("matched") is False:
                title += " · 仅预览"
            lines.append("- " + _markdown(title))
    return "\n".join(lines) + "\n"
