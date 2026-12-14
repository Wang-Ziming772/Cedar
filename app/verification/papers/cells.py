"""Construct and check individual cells against exact, versioned snippets."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from app.verification.comparison import Passage
from app.verification.contracts import ExperimentRow, PaperCell
from app.verification.facts import normal

FIELDS = {
    "model": "模型 / 系统",
    "dataset": "数据集",
    "language": "语种",
    "split": "划分",
    "protocol": "评测任务",
    "candidates": "候选规模",
    "baseline": "基线",
    "metric": "指标",
    "k": "K",
    "value": "结果",
    "unit": "单位",
    "direction": "指标方向",
    "conditions": "其他条件",
}
BLANK_MARKERS = frozenset(
    {"-", "--", "—", "–", "−", "n/a", "na", "none", "null", "未知", "无", "缺失", "未报告"}
)


def source_blank(row: dict) -> bool:
    return row["cells"]["value"].get("reason") == "source_blank"


METRIC = re.compile(
    r"(?<![a-z0-9])(?:MRR|nDCG|MAP|AP|Recall|Precision|[PR](?=\s*[@-]\d)|F1|"
    r"Acc(?:uracy)?|BLEU|ROUGE-[12L]|hit(?: rate)?|latency|throughput|perplexity|"
    r"loss|RMSE|MAE|MSE|EM|WER|CER|AUC|AUROC|MCC|exact match)(?![a-z])"
    r"|准确率|正确率|召回率|精确率|时延|延迟|吞吐量|损失|困惑度",
    re.I | re.ASCII,
)
CUTOFF = re.compile(r"(?:@|top[\s-]*|\bK\s*[=:]\s*)(\d+(?:,\d{3})*)(?![\d.])", re.I | re.ASCII)
NUMERIC = re.compile(
    r"(?<![A-Za-z0-9@.])[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?!\d|\.\d)|"
    r"(?<![A-Za-z0-9.])[-+]?\.\d+"
)
_UNIT = re.compile(
    r"%|×\s*100|(?<![a-z])(?:ns|[μm]?s|seconds?|milliseconds?|tokens?/s|qps|[kmg]i?b|"
    r"points?|percent)(?![a-z])|毫秒|微秒|秒|百分点|分值",
    re.I | re.ASCII,
)
_BIGGER = re.compile(r"越高越好|越大越好|更高更好|higher|larger|↑|↑better", re.I)
_SMALLER = re.compile(r"越低越好|越小越好|更低更好|lower|smaller|↓", re.I)


def stable_id(*pieces: object) -> str:
    return hashlib.sha256("\x00".join(map(str, pieces)).encode()).hexdigest()[:22]


def numeric(text: str) -> Decimal | None:
    raw = normal(text)
    if len(raw) > 40 or not NUMERIC.fullmatch(raw):
        return None
    try:
        value = Decimal(raw.replace(",", ""))
        return value if value.is_finite() and abs(value) <= Decimal("1e20") else None
    except InvalidOperation:
        return None


def norm(text: str) -> str:
    return re.sub(r"[\s_‐‑–-]+", "", normal(text))


def metric_name(label: str) -> str:
    found = METRIC.search(label)
    return found[0] if found else ""


def unit_of(label: str) -> str:
    found = _UNIT.search(label)
    return found[0] if found else ""


def direction_of(metric: str, heading: str = "") -> str:
    if _BIGGER.search(heading):
        return "↑"
    if _SMALLER.search(heading):
        return "↓"
    if not metric_name(metric):
        return ""
    if norm(metric) in {
        "latency",
        "rmse",
        "mae",
        "mse",
        "wer",
        "cer",
        "loss",
        "perplexity",
        "时延",
        "延迟",
        "损失",
        "困惑度",
    }:
        return "↓"
    return "↑"


@dataclass(frozen=True)
class Quote:
    passage: Passage
    start: int
    end: int
    box: tuple[float, ...] = ()

    @property
    def text(self) -> str:
        return self.passage.text[self.start : self.end]

    def ref(self) -> dict:
        p = self.passage
        if not (0 <= self.start < self.end <= len(p.text)) or not self.text.strip():
            raise ValueError("Invalid excerpt")
        addr = p.citation(self.text)
        return {
            **addr,
            "id": stable_id(p.version, p.id, self.start, self.end),
            "start": self.start,
            "end": self.end,
            "display_location": addr["location"],
            "location": {
                key: p.locator[key]
                for key in ("page", "row", "kind", "table_id", "bbox")
                if key in p.locator
            },
            **({"bbox": list(self.box)} if self.box else {}),
        }


def missing(reason: str = "not_found") -> dict:
    return PaperCell(status="insufficient", origin="unknown", reason=reason).model_dump()


def manual(value: str) -> dict:
    return PaperCell(
        value=value, status="unverified", origin="manual", reason="edited"
    ).model_dump()


def literal(key: str, value: str, excerpt: str) -> bool:
    """Boundary-aware string match. Do not find 5 inside 35, or v1 in v10."""
    if not value.strip():
        return False
    text = normal(excerpt)
    if key in {"value", "k", "candidates"}:
        expected = numeric(value)
        if expected is None:
            return False
        if key == "k" and any(numeric(m[1]) == expected for m in CUTOFF.finditer(text)):
            return True
        return any(numeric(m[0]) == expected for m in NUMERIC.finditer(text))
    if key == "direction" and value in {"↑", "↓"}:
        return bool((_BIGGER if value == "↑" else _SMALLER).search(text))
    word = re.escape(normal(value))
    prefix = r"(?<![a-z0-9_])" if re.match("[a-z0-9]", normal(value)) else ""
    suffix = r"(?![a-z0-9_])" if re.search("[a-z0-9]$", normal(value)) else ""
    if key == "model":
        suffix += r"(?![.+-][a-z0-9])"
    return bool(re.search(prefix + word + suffix, text))


def make_row(
    version: str,
    anchor: str,
    basis: str,
    bindings: dict[str, tuple[str, list[Quote]]],
    *,
    inferred: Iterable[str] = (),
) -> dict:
    refs = {}
    cells = {}
    for name in FIELDS:
        value, excerpts = bindings.get(name, ("", []))
        value = value.strip()
        if not value or not excerpts or len(value) > 350:
            cells[name] = missing()
            continue
        if not all(q.passage.version == version for q in excerpts):
            cells[name] = missing("different_source")
            continue
        ids = []
        for quote in excerpts[:6]:
            ev = quote.ref()
            refs[ev["id"]] = ev
            ids.append(ev["id"])
        cells[name] = PaperCell(
            value=value,
            status="supported",
            origin="inference" if name in inferred else "excerpt",
            ref_ids=list(dict.fromkeys(ids)),
        ).model_dump()
    row = ExperimentRow(
        id=stable_id(version, anchor),
        source_version_id=version,
        anchor=anchor,
        basis=basis,
        cells=cells,
        evidence=list(refs.values()),
    ).model_dump()
    validate_row(row)
    return row


def text_of(row: dict, key: str) -> str:
    cell = row["cells"][key]
    return cell["value"] if cell["status"] == "supported" else ""


def required(row: dict) -> set[str]:
    fields = {
        "model",
        "dataset",
        "split",
        "language",
        "protocol",
        "metric",
        "value",
        "unit",
        "direction",
    }
    metric, protocol = norm(text_of(row, "metric")), norm(text_of(row, "protocol"))
    if metric in {"mrr", "p", "r", "recall", "precision", "ndcg", "hit", "hitrate", "召回率"}:
        fields.add("k")
    if "rerank" in protocol or "重排" in protocol:
        fields.update({"candidates", "baseline"})
    return fields


def _supported(name: str, cell: dict, refs: dict, cells: dict) -> bool:
    ids = cell.get("ref_ids") or []
    if not ids or not all(i in refs for i in ids):
        return False
    value = cell["value"]
    quotes = [refs[i]["excerpt"] for i in ids]
    if cell.get("origin") == "inference":
        if name == "direction":
            metric = cells["metric"]["value"]
            return value == direction_of(metric) and any(
                literal("metric", metric, q) for q in quotes
            )
        if name == "unit":
            # Preserve author-reported scale. Never infer % from a number in [0, 100].
            return value == "原表分值" and any(
                literal("value", cells["value"]["value"], q) for q in quotes
            )
        return False
    return cell.get("origin") == "excerpt" and any(literal(name, value, q) for q in quotes)


def validate_row(row: dict[str, Any]) -> None:
    """Re-run after publication, edit or recheck. No orphaned references or derived support."""
    cells = row["cells"]
    refs = {
        r["id"]: r for r in row["evidence"] if r["source_version_id"] == row["source_version_id"]
    }
    retained = set()
    for name, cell in cells.items():
        if name == "value" and source_blank(row):
            ids = cell["ref_ids"]
            if (
                row["basis"] == "table"
                and not cell["value"]
                and cell["status"] == "insufficient"
                and cell["origin"] == "excerpt"
                and len(ids) == 1
                and normal(refs.get(ids[0], {}).get("excerpt", "")) in BLANK_MARKERS
            ):
                retained.update(ids)
            else:
                cells[name] = missing("invalid_evidence")
            continue
        if cell["status"] == "supported":
            if not _supported(name, cell, refs, cells):
                cells[name] = missing("invalid_evidence")
                continue
            if name == "value" and numeric(cell["value"]) is None:
                cells[name] = missing("invalid_number")
                continue
            if name in {"k", "candidates"} and not re.fullmatch(
                r"[1-9]\d*", cell["value"].replace(",", "")
            ):
                cells[name] = missing("invalid_count")
                continue
            retained.update(cell["ref_ids"])
    row["evidence"] = [ref for key, ref in refs.items() if key in retained]
    # The source explicitly leaves this measurement blank. Its other missing
    # settings do not represent a pending numeric comparison.
    necessary = {"value"} if source_blank(row) else required(row)
    row["gaps"] = [
        name
        for name in FIELDS
        if not text_of(row, name) and (name in necessary or cells[name]["origin"] == "manual")
    ]
    row["needs_verification"] = bool(row["gaps"])
    row["status"] = "unverified" if row["gaps"] else "supported"
