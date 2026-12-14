"""Conservative reading hints. Keep all generated hints outside the quoted text."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from typing import Any

TABLE_CAPTION = re.compile(
    r"^[ \t]*(?:table[ \t]*|表格?[ \t]*)([a-z]?\d+(?:[.-]\d+)*[a-z]?|[ivxlcdm]{1,8})"
    r"(?:[ \t]*[:：.．\u2013\u2014]|[ \t]{2,}|[ \t]+(?=[\u3400-\u9fff])|[ \t]*$)",
    re.IGNORECASE | re.MULTILINE,
)
_HEADING = re.compile(
    r"(?:[1-9]\d?(?:\.\d{1,2}){0,3}\.?[ \t]+[A-Z\u3400-\u9fff][^\n]{1,92}|"
    r"第[一二三四五六七八九十百\d]+[章节][ \t]*[^\n]{1,80}|"
    r"(?:[Aa]ppendix\s+[A-Z]|[A-Z]\.)[ \t]+[A-Z][^\n]{1,78})"
)
_STANDARD = {
    "abstract",
    "introduction",
    "methods",
    "methodology",
    "experimental setup",
    "evaluation",
    "experiments",
    "results",
    "discussion",
    "conclusion",
    "conclusions",
    "limitations",
    "related work",
    "references",
    "appendix",
    "摘要",
    "引言",
    "实验",
    "实验设置",
    "结论",
    "局限性",
    "参考文献",
}


def heading_of(text: str) -> str | None:
    """Use a standalone heading line, never a paragraph or a page number."""
    lines = text.strip().splitlines()[:2]
    if not lines:
        return None
    first = lines[0].strip()
    if len(lines) > 1 and re.fullmatch(r"[1-9]\d?(?:\.\d{1,2}){0,3}\.?", first):
        first += " " + lines[1].strip()
    if first.casefold() in _STANDARD:
        return first
    if (
        _HEADING.fullmatch(first)
        and not first.endswith((".", "。", ",", "，", ";", "；"))
        and len(first.split()) < 13
        and len(re.findall(r"\d+", first)) <= 4
        and not re.search(r"\s{3,}|[=|]", first)
    ):
        return first
    return None


def heading_hint(text: str, section: str | None) -> str:
    """Index context only. This is never returned as evidence."""
    if not section or text.startswith(section):
        return text
    return f"{section[:200]}\n{text}"


def caption_of(text: str) -> tuple[str, str] | None:
    match = TABLE_CAPTION.search(unicodedata.normalize("NFKC", text))
    if match is None:
        return None
    caption = match.string[match.start() :].splitlines()[0].strip()
    return match[1].lower(), caption[:180]


def table_neighbors(
    blocks: Sequence[tuple],
    caption_index: int,
    direction: int,
    claimed: set[int],
) -> list[int]:
    """Find rows contiguous with a caption, including one-column and stacked cells."""
    caption = prev = blocks[caption_index]
    found: list[int] = []
    numeric = 0
    for step in range(1, 11):
        index = caption_index + direction * step
        if index in claimed or index < 0 or index >= len(blocks):
            break
        block = blocks[index]
        text = block[4].strip()
        if block[6] or not text or len(text) > 1600 or TABLE_CAPTION.match(text):
            break
        gap = block[1] - prev[3] if direction > 0 else prev[1] - block[3]
        overlap = min(block[2], caption[2]) - max(block[0], caption[0])
        if (
            not -3 <= gap <= 18
            or overlap < min(block[2] - block[0], caption[2] - caption[0]) * 0.65
        ):
            break
        # A line of prose beside a table is not an experimental row.
        lines = text.splitlines()
        digits = re.findall(r"(?<!\S)[+−-]?(?:\d+(?:[.,]\d+)*|\.\d+)%?(?=\s|$)", text)
        if (
            any(len(line) > 115 for line in lines)
            or (len(lines) == 1 and text.endswith((".", "。", "!", "?")))
            or (len(digits) == 0 and (len(text) > 145 or len(text.split()) > 22))
        ):
            break
        if not digits and found and not numeric:
            break
        found.append(index)
        numeric += len(digits)
        prev = block
        if not digits and numeric:
            break
    return found if numeric >= 2 else []


def table_locators(blocks: Sequence[tuple]) -> dict[int, dict[str, str]]:
    """Associate rows with their table on this page. Do not join across page breaks."""
    tags: dict[int, dict[str, str]] = {}
    for i, block in enumerate(blocks):
        if block[6] or not (caption := caption_of(block[4])):
            continue
        number, label = caption
        before = table_neighbors(blocks, i, -1, set(tags))
        after = table_neighbors(blocks, i, 1, set(tags))
        indices = max((before, after), key=len)
        for member in [i, *indices]:
            tags[member] = {"table_id": number, "table_caption": label}
    return tags


def cell_ranges(text: str) -> list[list[list[int]]]:
    """Recover only unambiguous delimited cells, with offsets into the exact span."""
    rows: list[list[list[int]]] = []
    cursor = 0
    for raw in text.splitlines(keepends=True):
        line = raw.rstrip("\r\n")
        if "|" in line and (r"\|" in line or "\t" in line):
            # Ambiguous delimiters need a proper Markdown parser. Keep the excerpt.
            return []
        delimiter = r"\|" if "|" in line else r"\t" if "\t" in line else r" {2,}"
        end = left = 0
        cells = []
        for match in [*re.finditer(delimiter, line), None]:
            right = match.start() if match else len(line)
            raw_cell = line[left:right]
            token = raw_cell.strip()
            end = cursor + right
            if token:
                a = cursor + left + len(raw_cell) - len(raw_cell.lstrip())
                cells.append([a, a + len(token)])
            elif "\t" in line or (left and match and "|" in line):
                # A missing value has a column position but cannot be quoted.
                cells.append([end, end])
            if match:
                left = match.end()
        cursor += len(raw)
        if len(cells) >= 2 and not all(re.fullmatch(r":?-+:?", text[a:b]) for a, b in cells):
            rows.append(cells)
    if not rows or len({len(row) for row in rows}) > 1:
        return []
    return rows[:40]


def locate_table_lines(
    blocks: Sequence[dict],
    bbox: Sequence[float],
    text: str,
) -> list[list[int | float]]:
    """Attach positions only if the ordered PDF lines reproduce the entire text.

    A PDF row often appears as several lines at the same y coordinate. Keep
    the physical boxes and character ranges, without synthesizing a quotation.
    """
    left, top, right, bottom = bbox
    cursor = 0
    locators: list[list[int | float]] = []
    for block in blocks:
        x0, y0, x1, y1 = block["bbox"]
        if x0 < left - 0.5 or y0 < top - 0.5 or x1 > right + 0.5 or y1 > bottom + 0.5:
            continue
        for line in block.get("lines", []):
            raw = "".join(span.get("text", "") for span in line["spans"]).strip()
            if not raw:
                continue
            start = text.find(raw, cursor)
            if start < 0 or text[cursor:start].strip() or len(locators) >= 320:
                return []
            cursor = start + len(raw)
            locators.append([start, cursor, *(round(v, 2) for v in line["bbox"])])
    return [] if text[cursor:].strip() else locators


def index_text(item: dict[str, Any]) -> str:
    body = item["content"]
    caption = item.get("table_caption")
    if caption and caption not in body:
        body = f"{caption}\n{body}"
    return heading_hint(body, item.get("section"))
