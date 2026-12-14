"""Read aligned PDF rows and delimited tables without crossing a page or a panel."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from statistics import median

from app.ingestion.structure import TABLE_CAPTION, cell_ranges
from app.verification.comparison import Passage, terms
from app.verification.facts import normal
from app.verification.papers.cells import (
    BLANK_MARKERS,
    CUTOFF,
    FIELDS,
    METRIC,
    NUMERIC,
    Quote,
    direction_of,
    make_row,
    metric_name,
    norm,
    numeric,
    source_blank,
    stable_id,
    text_of,
    unit_of,
    validate_row,
)

_NAMES = {
    "model": "model method retriever system approach name 模型 方法 系统 名称 算法 检索器",
    "dataset": "dataset corpus benchmark 数据集 语料 评测集 基准",
    "split": "split subset 划分 分集 子集",
    "language": "language lang 语言 语种",
    "protocol": "protocol task 任务 协议 评测任务",
    "baseline": "baseline reference 基线 对照",
    "candidates": "candidates pool 候选数 候选规模 候选集大小",
    "metric": "metric measure 指标 评价指标",
    "k": "k cutoff 截断",
    "unit": "unit scale 单位",
    "value": "value score result 结果 数值 得分",
    "direction": "direction better 方向",
    "conditions": "variant setting configuration conditions training 条件 设置 训练 配置",
}
_LABELS = {name: k for k, names in _NAMES.items() for name in names.split()}
_SPLIT = re.compile(
    r"(?<![a-z])(?:local )?(?:dev(?:elopment)?|eval(?:uation)?|validation|test|train(?:ing)?)"
    r"(?: set)?(?![a-z])|训练集|验证集|开发集|测试集",
    re.I | re.ASCII,
)
_TASK = re.compile(
    r"re[\s‐‑-]?ranking|full retrieval|end-to-end retrieval|passage ranking|"
    r"retrieval accuracy|classification|question answering|重排|端到端检索|文本分类|问答",
    re.I,
)
_DATASET = re.compile(
    r"\b(?:MS[ -]?MARCO|BEIR|TREC-CAR|TREC(?:-DL)?|NQ|Natural Questions|SQuAD|"
    r"TriviaQA|WQ|Robust04|MIRACL|MTEB|FEVER|ImageNet|CIFAR-\d+|MNIST)\b",
    re.I | re.ASCII,
)
_LANG = re.compile(
    r"(?<![a-z])(?:English|Chinese|German|Japanese|French)(?![a-z])|中文|英文|汉语|英语", re.I
)
_CANDIDATES = re.compile(
    r"(?:[Tt]op[ -]?|候选(?:文档|段落)?(?:数|规模)?(?:为|共|[:：])?\s*)(\d+(?:,\d{3})*)"
    r"(?=[ -]*(?:passages?|documents?|results?|candidates?|条|个|篇|段))",
    re.I,
)
_BASELINE = re.compile(r"(?<![a-z0-9])(?:bm25(?:\s*\+\s*rm3)?|tf-idf)(?![a-z0-9])", re.I)
_ROW_LIMIT = 16


@dataclass(frozen=True)
class Line:
    quote: Quote
    x: float
    y: float
    height: float

    @property
    def text(self) -> str:
        return self.quote.text.strip()


@dataclass
class Grid:
    rows: list[list[Line]]
    caption: Quote | None
    location: str
    # A shared upper header maps to the centers of its child columns. Every
    # binding still points to the original printed text and box.
    parents: dict[float, Line] = field(default_factory=dict)


def _centered_labels(rows: list[list[Line]]) -> list[list[Line]]:
    """Recognize a vertically centered setting spanning exactly two measured rows.

    Require an explicit setting header, same columns above/below and a unique
    inter-row label to the left. Never fill forward across pages or sections.
    """
    if len(rows) < 4:
        return rows
    labels = [
        line
        for band in rows[:2]
        for line in band
        if _name(line.text) in {"conditions", "dataset", "split", "language", "protocol"}
    ]
    if not labels:
        return rows
    output = []
    i = 0
    while i < len(rows):
        if i + 2 < len(rows) and len(rows[i + 1]) == 1:
            first, [label], second = rows[i : i + 3]
            height = label.height
            if (
                _has_measurement(first)
                and _has_measurement(second)
                and len(first) == len(second)
                and abs(label.y - (first[0].y + second[0].y) / 2) < height * 0.18
                and 0.75 * height < second[0].y - first[0].y < 1.8 * height
                and label.quote.box[2] < min(first[0].quote.box[0], second[0].quote.box[0])
                and sum(abs(label.x - h.x) < height * 1.4 for h in labels) == 1
                and all(abs(a.x - b.x) < height for a, b in zip(first[1:], second[1:], strict=True))
                and not _result(label)
            ):
                output.extend([[label, *first], [label, *second]])
                i += 3
                continue
        output.append(rows[i])
        i += 1
    return output


def _repeated_axes(rows: list[list[Line]]) -> dict[float, Line]:
    """An independently repeated sub-header sequence can establish a column span."""
    for upper, lower in zip(rows[:5], rows[1:6], strict=False):
        if _has_measurement(lower) or len(lower) < 4:
            continue
        groups = [
            h for h in upper if h.x >= lower[0].x and (CUTOFF.search(h.text) or metric_name(h.text))
        ]
        if len(groups) < 2 or len(lower) % len(groups) or len(groups) > 8:
            continue
        size = len(lower) // len(groups)
        labels = [norm(x.text) for x in lower[:size]]
        if size < 2 or len(set(labels)) != size or not all(labels):
            continue
        if not all(_DATASET.fullmatch(c.text) or _SPLIT.fullmatch(c.text) for c in lower):
            continue
        mapped = {}
        for i, parent in enumerate(groups):
            children = lower[i * size : (i + 1) * size]
            center = (children[0].x + children[-1].x) / 2
            if [norm(x.text) for x in children] != labels or abs(parent.x - center) > max(
                parent.height, (children[-1].x - children[0].x) * 0.1
            ):
                break
            mapped.update({child.x: parent for child in children})
        else:
            return mapped
    return {}


def _pdf_grid(passages: list[Passage], table: str) -> Grid:
    lines = []
    caption = None
    for p in passages:
        for a, b, x0, y0, x1, y1 in p.locator.get("table_lines", []):
            q = Quote(p, a, b, (x0, y0, x1, y1))
            if TABLE_CAPTION.match(q.text):
                stop = min(len(p.text), a + 600)
                caption = Quote(p, a, stop)
                break
            if q.text.strip() and y1 > y0:
                lines.append(Line(q, (x0 + x1) / 2, (y0 + y1) / 2, y1 - y0))
    rows: list[list[Line]] = []
    for cell in sorted(lines, key=lambda cell: (cell.y, cell.x)):
        if rows:
            row = rows[-1]
            if abs(cell.y - median(c.y for c in row)) <= 0.4 * max(cell.height, row[0].height):
                row.append(cell)
                continue
        rows.append([cell])
    if caption:
        # Text below a caption is rarely part of the same result table.
        for i, row in enumerate(rows):
            if any(
                cell.quote.passage.id == caption.passage.id and cell.quote.start >= caption.start
                for cell in row
            ):
                rows = rows[:i]
                break
    aligned = _centered_labels([sorted(row, key=lambda c: c.x) for row in rows])
    return Grid(aligned, caption, table, _repeated_axes(aligned))


def grids(passages: Sequence[Passage]) -> list[Grid]:
    pdf: dict[tuple, list[Passage]] = defaultdict(list)
    output = []
    for passage in passages:
        loc = passage.locator
        if loc.get("table_id") and loc.get("table_lines"):
            pdf[loc.get("page"), loc["table_id"]].append(passage)
            continue
        ranges = loc.get("cell_ranges") or (
            cell_ranges(passage.text) if "|" in passage.text or "\t" in passage.text else []
        )
        if len(ranges) < 2:
            continue
        rows = [
            [Line(Quote(passage, a, b), float(j), float(i), 1) for j, (a, b) in enumerate(bounds)]
            for i, bounds in enumerate(ranges)
        ]
        caption = TABLE_CAPTION.search(passage.text)
        output.append(
            Grid(
                rows,
                Quote(
                    passage,
                    caption.start(),
                    passage.text.find("\n", caption.start())
                    if "\n" in passage.text[caption.start() :]
                    else len(passage.text),
                )
                if caption
                else None,
                "text:" + passage.id,
            )
        )
    for (page, number), group in pdf.items():
        if len(group) <= 40:
            output.append(_pdf_grid(group, f"p{page}.t{number}"))
    return output


def _result(line: Line) -> tuple[str, str] | None:
    raw = normal(line.text).rstrip("†‡⋆* ")
    found = NUMERIC.match(raw)
    if not found:
        return None
    value, suffix = found[0], raw[found.end() :].strip()
    if numeric(value) is None or (suffix and unit_of(suffix) != suffix):
        return None
    return value, suffix


def _name(text: str) -> str:
    return _LABELS.get(norm(text), "")


def _header(lines: list[Line], x: float) -> Line | None:
    if not lines:
        return None
    ordered = sorted(lines, key=lambda cell: abs(cell.x - x))
    best = ordered[0]
    if len(ordered) > 1 and abs(ordered[1].x - x) - abs(best.x - x) < 0.01:
        return None
    # A centered super-heading can span multiple score columns. Don't assign
    # an unrelated far-left method label to a narrow numeric column.
    if best.quote.box and not best.quote.box[0] - 12 <= x <= best.quote.box[2] + 12:
        return None
    if not best.quote.box and abs(best.x - x) > 0.01:
        return None
    return best


def candidate_context(text: str) -> str:
    """Join PDF line-break hyphens only for searching around a literal count."""
    return re.sub(r"(?<=[a-z])-\s*\n\s*(?=[a-z])", "", text)


def _from_headings(
    headings: list[Line],
    caption: Quote | None,
) -> dict[str, tuple[str, list[Quote]]]:
    """Derive settings only from this column's header and its own table caption."""
    result = {}
    for q in [h.quote for h in headings] + ([caption] if caption else []):
        mapping = {
            "dataset": _DATASET,
            "split": _SPLIT,
            "language": _LANG,
            "protocol": _TASK,
            "baseline": _BASELINE,
            "candidates": _CANDIDATES,
        }
        for key, pattern in mapping.items():
            if key in result:
                continue
            unique = {}
            text = candidate_context(q.text) if key == "candidates" else q.text
            for match in pattern.finditer(text):
                value = match[1] if key == "candidates" else match[0]
                unique.setdefault(normal(value), value)
            values = list(unique.values())
            if len(values) == 1:
                result[key] = values[0], [q]
    return result


def _has_measurement(row: list[Line]) -> bool:
    return len(row) >= 2 and any(_result(cell) for cell in row[1:]) and not _result(row[0])


def _field_columns(headings: list[list[Line]], row: list[Line]) -> dict[str, int]:
    mapping = {}
    for header in headings:
        for line in header:
            key = _name(line.text)
            if not key:
                continue
            closest = min(range(len(row)), key=lambda k: abs(row[k].x - line.x))
            if _header(header, row[closest].x) == line or (
                key in {"model", "conditions"} and closest <= 1
            ):
                mapping[key] = closest
    return mapping


def _assemble(
    grid: Grid,
    headings: list[list[Line]],
    line: list[Line],
    columns: dict[str, int],
    j: int,
    *,
    keep_markers: bool = False,
) -> dict | None:
    measured = _result(line[j])
    marked = keep_markers and normal(line[j].text) in BLANK_MARKERS
    if not measured and not marked:
        return None
    value, suffix = measured or ("", "")
    header = [h for band in reversed(headings) if (h := _header(band, line[j].x))]
    parent = next((grid.parents[h.x] for h in header if h.x in grid.parents), None)
    if parent and parent not in header:
        header.append(parent)
    info = _from_headings(header, grid.caption)
    for key, idx in columns.items():
        cell = line[idx]
        if (
            key != "value"
            and cell.text.strip()
            and (
                normal(cell.text) not in BLANK_MARKERS
                or (key == "conditions" and normal(cell.text) == "none")
            )
        ):
            info[key] = cell.text, [cell.quote]
    if "model" not in info:
        return None
    axis = next((h for h in header if metric_name(h.text)), None)
    if "metric" in info:
        label = info["metric"][0]
        metric_quote = info["metric"][1][0]
    elif axis is not None:
        label = axis.text
        metric_quote = axis.quote
    elif parent and CUTOFF.fullmatch(parent.text) and grid.caption:
        # A Top-k group alone is not a metric. Bind only if the caption
        # explicitly defines a single measure for those exact column groups.
        names = {norm(m[0]): m[0] for m in METRIC.finditer(grid.caption.text)}
        declared = {norm(m[0]) for m in CUTOFF.finditer(grid.caption.text)}
        if len(names) != 1 or not {norm(p.text) for p in grid.parents.values()} <= declared:
            return None
        label = next(iter(names.values()))
        metric_quote = grid.caption
    else:
        return None
    metric = metric_name(label) or label
    info["metric"] = metric, [metric_quote]
    if cut := CUTOFF.search(label):
        info["k"] = cut[1], [metric_quote]
    elif parent and (cut := CUTOFF.search(parent.text)):
        info["k"] = cut[1], [parent.quote]
    info["value"] = value, [line[j].quote]
    inferred = []
    if suffix:
        info["unit"] = suffix, [line[j].quote]
    elif unit := unit_of(label):
        info["unit"] = unit, [metric_quote]
    elif not marked and "unit" not in info and metric_name(metric):
        info["unit"] = "原表分值", [line[j].quote, metric_quote]
        inferred.append("unit")
    if "direction" not in info and (direction := direction_of(metric, label)):
        info["direction"] = direction, [metric_quote]
        if direction not in label:
            inferred.append("direction")
    p = line[j].quote.passage
    # Keep the original cell identity for targeted rechecks after a user edit.
    address = stable_id(p.version, p.id, line[j].quote.start, grid.location, j)
    row = make_row(p.version, address, "table", info, inferred=inferred)
    if not text_of(row, "model") or (not marked and not text_of(row, "value")):
        return None
    if marked:
        # Show what the author printed. A dash is neither zero nor evidence of
        # an absent experiment elsewhere in the paper.
        ref = line[j].quote.ref()
        row["cells"]["value"].update(origin="excerpt", reason="source_blank", ref_ids=[ref["id"]])
        row["evidence"].append(ref)
        validate_row(row)
    row["table"] = {
        "id": grid.location,
        "column": j,
        "header_ids": [h.quote.ref()["id"] for h in header],
        "caption": grid.caption.text[:230] if grid.caption else "",
        **({"column_group": parent.text} if parent else {}),
    }
    return row


def _grid_rows(grid: Grid, *, keep_markers: bool = False) -> list[dict]:
    def result_line(line: list[Line]) -> bool:
        return _has_measurement(line) or (
            keep_markers
            and len(line) >= 2
            and bool(line[0].text)
            and all(normal(cell.text) in BLANK_MARKERS for cell in line[1:])
        )

    first = next((i for i, line in enumerate(grid.rows) if result_line(line)), 0)
    if not first or first > 6:
        return []
    headings = grid.rows[:first]
    out = []
    # Rows with different shapes are not concatenated or silently shifted.
    width = len(grid.rows[first])
    for line in grid.rows[first:]:
        if not result_line(line) or len(line) != width or width > 40:
            continue
        columns = _field_columns(headings, line)
        if "model" not in columns:
            if _name(line[0].text) or any(_name(c.text) in {"model", "dataset"} for c in line[1:]):
                continue
            columns["model"] = 0
        values = (
            [columns["value"]]
            if "value" in columns
            else [j for j in range(1, len(line)) if j not in columns.values()]
        )
        for j in values:
            row = _assemble(grid, headings, line, columns, j, keep_markers=keep_markers)
            if row is not None:
                out.append(row)
    return out


def matches_metrics(row: dict, metrics: list[str]) -> bool:
    if not metrics:
        return True
    measure = norm(text_of(row, "metric"))
    cutoff = text_of(row, "k").replace(",", "")
    for requested in metrics:
        label = norm(metric_name(requested) or requested)
        cut = CUTOFF.search(requested)
        if (
            cut
            and CUTOFF.fullmatch(requested)
            and norm((row.get("table") or {}).get("column_group", "")) == norm(requested)
            and cut[1].replace(",", "") == cutoff
        ):
            return True
        if measure == label and (not cut or cut[1].replace(",", "") == cutoff):
            return True
    return False


def table_rows(
    passages: Sequence[Passage],
    goal: str,
    metrics: list[str],
    *,
    anchors: set[str] | None = None,
    limit: int = _ROW_LIMIT,
    blanks: list[dict] | None = None,
) -> tuple[list[dict], int]:
    """Return the most relevant settings in the original author order, plus total hits."""
    candidates = []
    markers = []
    query = terms(goal)
    targets = {m[1].lower() for m in re.finditer(r"(?:表格?|table)\s*(\d+(?:\.\d+)*)", goal, re.I)}
    for grid in grids(passages):
        if (
            targets
            and grid.location.startswith("p")
            and grid.location.split(".t")[-1] not in targets
        ):
            continue
        for row in _grid_rows(grid, keep_markers=blanks is not None):
            if anchors and row["anchor"] not in anchors:
                continue
            if not matches_metrics(row, metrics):
                continue
            text = " ".join(text_of(row, name) for name in FIELDS)
            rank = 4 * len(terms(text_of(row, "model")) & query) + len(terms(text) & query)
            rank += 2 * len(terms(text_of(row, "metric")) & query)
            series = re.sub(r"\s*[\[(].*", "", text_of(row, "model")).strip(" +")
            if len(norm(series)) > 2 and norm(series) in norm(goal):
                rank += 16
            if text_of(row, "dataset") and norm(text_of(row, "dataset")) in norm(goal):
                rank += 10
            pool = markers if source_blank(row) else candidates
            pool.append((rank, len(pool), row))
    if blanks is not None:
        # Never displace a numeric result to show a blank.
        selected = sorted(markers, key=lambda item: -item[0])[:limit]
        blanks.extend(item[2] for item in sorted(selected, key=lambda item: item[1]))
    if len(candidates) <= limit:
        return [item[2] for item in candidates], len(candidates)
    # Keep Dev/Eval and other measurements of the same experimental row together.
    # A partial row is allowed only when that row alone exceeds the entire budget.
    grouped = defaultdict(list)
    for item in candidates:
        row = item[2]
        grouped[row["cells"]["model"]["ref_ids"][0]].append(item)
    by_relevance = sorted(grouped.values(), key=lambda group: -max(i[0] for i in group))
    top = []
    for group in by_relevance:
        if not top and len(group) > limit:
            top = sorted(group, key=lambda item: -item[0])[:limit]
        elif len(group) + len(top) <= limit:
            top.extend(group)
        if len(top) >= limit:
            break
    return [item[2] for item in sorted(top, key=lambda item: item[1])], len(candidates)
