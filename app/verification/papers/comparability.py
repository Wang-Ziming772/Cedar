"""Conservative comparison of reported values. All arithmetic is deterministic."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, localcontext
from itertools import combinations

from app.verification.facts import normal
from app.verification.papers.cells import (
    FIELDS,
    norm,
    numeric,
    required,
    source_blank,
    text_of,
    validate_row,
)

_KEYS = (
    "dataset",
    "split",
    "language",
    "protocol",
    "candidates",
    "baseline",
    "conditions",
    "metric",
    "k",
    "unit",
    "direction",
)
_LABELS = {
    "split": {
        "development": "dev",
        "developmentset": "dev",
        "开发集": "dev",
        "evalset": "eval",
        "evaluationset": "eval",
        "testset": "test",
        "测试集": "test",
        "训练集": "train",
        "验证集": "validation",
        "validationset": "validation",
    },
    "language": {"英语": "en", "英文": "en", "english": "en", "chinese": "zh", "中文": "zh"},
    "protocol": {"重排": "reranking", "rerank": "reranking"},
    "unit": {"percent": "%", "秒": "s", "毫秒": "ms", "seconds": "s", "milliseconds": "ms"},
    "metric": {"准确率": "accuracy", "召回率": "recall", "精确率": "precision"},
    "direction": {"higher": "↑", "lower": "↓", "越高越好": "↑", "越低越好": "↓"},
}


def _signature(row: dict, key: str) -> str:
    value = text_of(row, key)
    if key == "model":
        # Bibliographic suffixes are not configuration labels. Keep "(our training)",
        # "(base)", dates, and method variants even when the leading name matches.
        value = re.sub(
            r"\s*(?:\[\d+(?:,\s*\d+)*\]|\([A-Z][A-Za-z'’-]+ et al\.,?\s*(?:19|20)\d\d[a-z]?\))\s*$",
            "",
            value,
        )
    if key in ("k", "candidates"):
        return value.replace(",", "")
    if key in {"model", "baseline", "conditions"}:
        # Preserve signs, parameter sizes, versions, qualifiers, and ablations.
        value = normal(value)
        if key == "model":
            value = re.sub(r"\b(bert|t5)[ -]?(base|large)\b", r"\1\2", value)
        return value
    canonical = norm(value)
    return _LABELS.get(key, {}).get(canonical, canonical)


def same_column(a: dict, b: dict) -> bool:
    left = a.get("table") or {}
    right = b.get("table") or {}
    return bool(
        a["source_version_id"] == b["source_version_id"]
        and left.get("header_ids")
        and all(left.get(k) == right.get(k) for k in ("id", "column", "header_ids"))
    )


@dataclass(frozen=True)
class _Observation:
    row: dict
    signature: dict[str, str]
    required: set[str]
    edited: set[str]
    value: Decimal | None


def _observation(row: dict) -> _Observation:
    return _Observation(
        row,
        {key: _signature(row, key) for key in FIELDS},
        required(row),
        {key for key, cell in row["cells"].items() if cell["origin"] == "manual"},
        numeric(text_of(row, "value")),
    )


def compare(left: dict, right: dict) -> dict:
    return _compare(_observation(left), _observation(right))


def _compare(first: _Observation, second: _Observation) -> dict:
    left, right = first.row, second.row
    shared = same_column(left, right)
    outcome = {
        "left": left["id"],
        "right": right["id"],
        "scope": "column" if shared else "protocol",
        "status": "insufficient",
        "different": [],
        "missing": [],
        "shared_only": [],
    }
    must = first.required | second.required
    left_value, right_value = first.value, second.value
    edited = first.edited | second.edited
    missing = set()
    different = set()
    for name in (*_KEYS, "model", "value"):
        a, b = first.signature[name], second.signature[name]
        if name in edited:
            missing.add(name)
        elif a and b:
            if name not in {"model", "value"} and a != b:
                different.add(name)
        elif a or b or name in must:
            if shared and not a and not b and name in {"language", "candidates", "baseline"}:
                outcome["shared_only"].append(name)
            else:
                missing.add(name)
    if not shared and any(text_of(row, "unit") == "原表分值" for row in (left, right)):
        # MRR can be reported as 0.358 or 35.8. Never guess a cross-paper multiplier.
        missing.add("unit")
    outcome["different"] = [k for k in FIELDS if k in different]
    outcome["missing"] = [k for k in FIELDS if k in missing]
    same_system = bool(
        first.signature["model"] and first.signature["model"] == second.signature["model"]
    )
    if edited:
        return outcome
    if different:
        outcome["status"] = "incomparable"
        return outcome
    if left_value is None or right_value is None:
        return outcome
    if (
        same_system
        and left_value != right_value
        and all(
            first.signature[key] and second.signature[key] for key in ("metric", "dataset", "split")
        )
    ):
        outcome["status"] = "discrepancy" if missing else "conflict"
        return outcome
    if missing:
        return outcome
    if same_system:
        outcome["status"] = "agreement"
        return outcome
    # Only a signed difference on the reported scale. No causal or significance claim.
    with localcontext() as context:
        context.prec = 80  # A difference of two 40-character reported decimals.
        delta = right_value - left_value
    unit = text_of(left, "unit")
    outcome.update(
        status="comparable",
        calculation={
            "operation": "right_minus_left",
            "origin": "calculation",
            "value": format(delta, "f"),
            "unit": "个百分点" if first.signature["unit"] == "%" else unit,
            "operands": [
                {
                    "row_id": row["id"],
                    "value": text_of(row, "value"),
                    "ref_ids": row["cells"]["value"]["ref_ids"],
                    "source_version_id": row["source_version_id"],
                }
                for row in (left, right)
            ],
        },
    )
    return outcome


def refresh(report: dict) -> None:
    """Regenerate derived data. Human comments and unrelated rows stay unchanged."""
    rows = report["rows"]
    for row in rows:
        validate_row(row)
    # Parse each cell once even when several papers have many comparable experiments.
    observations = [_observation(row) for row in rows if not source_blank(row)]
    blanks = len(rows) - len(observations)
    pairs = [_compare(a, b) for a, b in combinations(observations, 2)]
    report["comparisons"] = pairs
    report["columns"] = FIELDS.copy()
    gaps = list(report.get("reading_gaps", []))
    for row in rows:
        if row["gaps"]:
            names = "、".join(FIELDS[x] for x in row["gaps"])
            model = row["cells"]["model"]["value"] or "未定位到实验"
            label = next(
                (
                    s["label"]
                    for s in report.get("sources", [])
                    if s["source_version_id"] == row["source_version_id"]
                ),
                "",
            )
            if source_blank(row):
                gaps.append(f"{label} · {model} {text_of(row, 'split')} 的原表单元格未给出数值。")
            else:
                gaps.append(f"{label} · {model} 仍需核实{names}。")
    counts = {
        key: sum(p["status"] == key for p in pairs)
        for key in (
            "comparable",
            "incomparable",
            "insufficient",
            "conflict",
            "discrepancy",
            "agreement",
        )
    }
    report["comparison_counts"] = counts
    if counts["conflict"] or counts["discrepancy"]:
        gaps.append("同名方法的原表数值不同，已并列保留。请核对实验设置、量纲和原文版本。")
    report["unresolved"] = list(dict.fromkeys(gaps))
    scored = sum(bool(text_of(row, "value")) for row in rows)
    versions = {r["id"]: r["source_version_id"] for r in rows}
    cross = sum(
        p["status"] == "comparable" and versions[p["left"]] != versions[p["right"]] for p in pairs
    )
    description = f"共 {len(rows)} 行，{scored} 个结果有原文定位。"
    if blanks:
        description += f"原表另有 {blanks} 处未给出数值，已列在表尾，不参与计算。"
    description += f"{counts['comparable']} 组可计算差值，其中 {cross} 组可跨论文比较。"
    if not cross:
        description += "现有证据不足以给出跨论文排名。"
    if counts["conflict"] or counts["discrepancy"]:
        count = counts["conflict"] + counts["discrepancy"]
        description += f"发现 {count} 处同名方法的数值分歧，已保留双方出处。"
    report["summary"] = description
