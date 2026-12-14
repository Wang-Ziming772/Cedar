"""Shared PDF reading order for searchable chunks and immutable source spans."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from app.ingestion.normalizer import normalize_text
from app.ingestion.structure import heading_of, table_locators

type Block = tuple[float, float, float, float, str, int, int]


def _prose_bounds(blocks: list[Block], width: float) -> tuple[float, float] | None:
    """Look for a column of prose, not separate numeric cells or running headers."""
    paragraphs = []
    for b in blocks:
        text = b[4].strip()
        if (
            width * 0.22 <= b[2] - b[0] <= width * 0.5
            and len(text) >= 60
            and "\n" in text
            and sum(c.isalpha() for c in text) >= 0.55 * len(text)
        ):
            paragraphs.append(b)
    if not paragraphs:
        return None
    if len(paragraphs) == 1 and paragraphs[0][4].strip().count("\n") < 4:
        return None
    return min(b[1] for b in paragraphs), max(b[3] for b in paragraphs)


def _order_band(blocks: list[Block], width: float) -> list[Block]:
    # Preserve the PDF engine's relative order inside each column, including
    # formula fragments and table rows. Move entire blocks only.
    left = [b for b in blocks if b[2] <= width / 2]
    right = [b for b in blocks if b[0] > width / 2]
    if not left or not right or len(left) + len(right) != len(blocks):
        return blocks
    a, b = _prose_bounds(left, width), _prose_bounds(right, width)
    if not a or not b:
        return blocks
    shared_height = min(a[1], b[1]) - max(a[0], b[0])
    gutter = min(x[0] for x in right) - max(x[2] for x in left)
    if shared_height < width * 0.055 or gutter < width * 0.008:
        return blocks
    return left + right


def reading_order(blocks: list[Block], width: float, rotation: int = 0) -> list[Block]:
    """Read a clear two-column region left to right, keeping spanning items in place.

    PyMuPDF's coordinate sort interleaves columns by vertical position. A full
    width title, equation or table is a hard boundary. Do not guess at rotated
    pages, narrow sidebars, or a page with no clear gutter and parallel prose.
    """
    if rotation or width <= 0:
        return blocks
    ordered: list[Block] = []
    band: list[Block] = []
    for block in blocks:
        if block[6] or block[0] <= width / 2 < block[2]:
            ordered.extend(_order_band(band, width))
            ordered.append(block)
            band = []
        else:
            band.append(block)
    ordered.extend(_order_band(band, width))
    return ordered


def page_outline(entries: Iterable[Sequence[Any]]) -> dict[int, str]:
    """A page with multiple outline entries cannot use the last one for its top."""
    titles: dict[int, set[str]] = {}
    for _, title, page in entries:
        if page >= 1 and title:
            titles.setdefault(page, set()).add(title)
    return {page: next(iter(names)) for page, names in titles.items() if len(names) == 1}


def initial_heading(
    blocks: list[Block], tables: dict, previous: str | None, outline: str | None
) -> str | None:
    """Visible headings take effect where they occur, not at a page break."""
    if outline and not any(
        heading_of(b[4]) for i, b in enumerate(blocks) if not b[6] and i not in tables
    ):
        return outline
    return previous


def page_segment(
    blocks: list[Block], page: int, previous: str | None, outline: str | None
) -> tuple[dict, str | None]:
    """One page per segment. Preserve section ranges through chunk overlap."""
    tables = table_locators(blocks)
    section = initial_heading(blocks, tables, previous, outline)
    parts: list[str] = []
    ranges: list[tuple[int, int, str | None]] = []
    cursor = 0
    for i, block in enumerate(blocks):
        if block[6] or not (text := normalize_text(block[4].strip()).strip()):
            continue
        if i not in tables:
            section = heading_of(text) or section
        start = cursor
        if ranges and ranges[-1][2] == section:
            start = ranges.pop()[0]
        cursor += len(text)
        ranges.append((start, cursor, section))
        parts.append(text)
        cursor += 1
    segment = {"page": page, "text": "\n".join(parts), "section": section}
    if len(ranges) > 1:
        segment.update(section=None, section_ranges=ranges)
    return segment, section
