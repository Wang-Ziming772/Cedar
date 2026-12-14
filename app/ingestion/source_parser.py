"""Extract immutable, addressable evidence from the supported source formats."""

from __future__ import annotations

import io
import re
import zipfile
from contextlib import suppress
from dataclasses import dataclass
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

from app.ingestion.pdf_layout import initial_heading, page_outline, reading_order
from app.ingestion.structure import (
    TABLE_CAPTION,
    caption_of,
    cell_ranges,
    heading_of,
    locate_table_lines,
    table_locators,
)

PARSER_VERSION = "cedar-3"
_MAX_SPAN_LENGTH = 1600
_MAX_OOXML_BYTES = 64 * 1024 * 1024
_MAX_PUBLIC_PDF_PAGES = 96
_MAX_PUBLIC_PDF_SPANS = 1800
_PDF_TABLE_CAPTION = TABLE_CAPTION
_PDF_TABLE_NUMBER = re.compile(r"(?<!\S)[+\-\u2212]?(?:\d+(?:[.,]\d+)*|\.\d+)%?(?=\s|$)")
_PDF_TABLE_NEIGHBOR_LIMIT = 6
_PDF_TABLE_MAX_GAP = 18
_MARKDOWN_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
_MARKDOWN_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})")
_PARAGRAPHS = re.compile(r"\S[\s\S]*?(?=\n[ \t]*\n|\Z)")
_WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

type _PDFBlock = tuple[float, float, float, float, str, int, int]


@dataclass(frozen=True)
class ExtractedSpan:
    text: str
    locator: dict
    section: str | None = None


@dataclass(frozen=True)
class ParsedSource:
    spans: list[ExtractedSpan]
    page_count: int | None = None
    missing_pages: tuple[int, ...] = ()
    issues: tuple[str, ...] = ()
    title: str | None = None

    @property
    def status(self) -> str:
        if not self.spans:
            return "failed"
        return "partial" if self.missing_pages or self.issues else "ready"

    @property
    def coverage(self) -> dict:
        return {
            "page_count": self.page_count,
            "missing_pages": list(self.missing_pages),
            "span_count": len(self.spans),
            "issues": list(self.issues),
            **({"reading_limits": ["TEXT_LAYER_ONLY", "FIGURES_AND_FORMULAS_UNVERIFIED"]}
               if self.page_count is not None else {}),
        }


def _span_parts(
    text: str,
    locator: dict,
    section: str | None,
    *,
    start: int = 0,
) -> list[ExtractedSpan]:
    """Bound excerpts while retaining their exact character offsets."""
    spans = []
    offset = 0
    while offset < len(text):
        end = min(offset + _MAX_SPAN_LENGTH, len(text))
        if end < len(text):
            boundary = max(
                text.rfind("\n", offset + _MAX_SPAN_LENGTH // 2, end),
                text.rfind(" ", offset + _MAX_SPAN_LENGTH // 2, end),
            )
            if boundary >= 0:
                end = boundary + 1
        fragment = text[offset:end]
        stripped = fragment.strip()
        if stripped:
            position = start + offset + len(fragment) - len(fragment.lstrip())
            detail = {**locator, "start": position, "end": position + len(stripped)}
            if caption := caption_of(stripped):
                detail.update(table_id=caption[0], table_caption=caption[1])
            if (detail.get("table_id") or "|" in stripped) and (grid := cell_ranges(stripped)):
                detail["cell_ranges"] = grid
            spans.append(
                ExtractedSpan(
                    stripped,
                    detail,
                    section,
                )
            )
        offset = end
    return spans


def _pdf_table_run(
    blocks: list[_PDFBlock], caption_index: int, step: int, claimed: set[int]
) -> list[int]:
    """Find nearby numeric rows and an optional header on one side of a caption."""
    caption = previous = blocks[caption_index]
    first_row: _PDFBlock | None = None
    header = None
    rows = []
    numeric_cells = 0
    for offset in range(1, _PDF_TABLE_NEIGHBOR_LIMIT + 1):
        index = caption_index + step * offset
        if not 0 <= index < len(blocks) or index in claimed:
            break
        block = blocks[index]
        x0, y0, x1, y1, text, _, block_type = block
        if block_type != 0 or len(text) > _MAX_SPAN_LENGTH or _PDF_TABLE_CAPTION.match(text):
            break
        gap = previous[1] - y1 if step == -1 else y0 - previous[3]
        overlap = min(x1, caption[2]) - max(x0, caption[0])
        if not -2 <= gap <= _PDF_TABLE_MAX_GAP:
            break
        if overlap < 0.85 * min(x1 - x0, caption[2] - caption[0]):
            break
        aligned_with = first_row or (blocks[header] if header is not None else None)
        if aligned_with and max(abs(x0 - aligned_with[0]), abs(x1 - aligned_with[2])) > 20:
            break

        words = text.split()
        count = len(_PDF_TABLE_NUMBER.findall(text))
        if count >= 3 and count * 2 >= len(words):
            first_row = first_row or block
            rows.append(index)
            numeric_cells += count
        elif header is None and (step == -1) == bool(rows) and (
            2 <= len(words) <= 24 and y1 - y0 <= 32 and not text.rstrip().endswith((".", "?", "!"))
        ):
            header = index
            if rows:
                break
        else:
            break
        previous = block

    if len(rows) < 2 and numeric_cells < 6:
        return []
    return rows if header is None else [*rows, header]


def _merge_pdf_tables(blocks: list[_PDFBlock]) -> list[_PDFBlock]:
    """Group captioned numeric runs using their original text and covering rectangle."""
    merged: dict[int, _PDFBlock] = {}
    claimed: set[int] = set()
    for index, caption in enumerate(blocks):
        if caption[6] != 0 or not _PDF_TABLE_CAPTION.match(caption[4]):
            continue
        preceding = _pdf_table_run(blocks, index, -1, claimed)
        following = _pdf_table_run(blocks, index, 1, claimed)
        rows = max(preceding, following, key=len)
        if not rows:
            continue
        indices = sorted([index, *rows])
        group = [blocks[member] for member in indices]
        if sum(len(block[4]) + 1 for block in group) > _MAX_SPAN_LENGTH:
            continue
        merged[indices[0]] = (
            min(block[0] for block in group),
            min(block[1] for block in group),
            max(block[2] for block in group),
            max(block[3] for block in group),
            "\n".join(block[4].rstrip() for block in group),
            caption[5],
            0,
        )
        claimed.update(indices)
    if not merged:
        return blocks
    return [
        merged.get(index, block)
        for index, block in enumerate(blocks)
        if index in merged or index not in claimed
    ]


def _extract_pdf(data: bytes, *, public: bool = False) -> ParsedSource:
    import pymupdf

    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        if pdf.needs_pass:
            return ParsedSource([], issues=("PDF_ENCRYPTED",))
        title = None
        if public:
            title = " ".join(((pdf.metadata or {}).get("title") or "").split())[:255] or None
        page_count = pdf.page_count
        last_page = min(page_count, _MAX_PUBLIC_PDF_PAGES) if public else page_count
        spans: list[ExtractedSpan] = []
        missing_pages: list[int] = []
        try:
            headings = page_outline(pdf.get_toc())
        except (RuntimeError, ValueError):
            headings = {}
        section = None
        for physical_page in range(1, last_page + 1):
            page_spans: list[ExtractedSpan] = []
            try:
                page = pdf[physical_page - 1]
                blocks = reading_order(
                    page.get_text("blocks", sort=True), page.cropbox.width, page.rotation
                )
            except (RuntimeError, ValueError):
                missing_pages.append(physical_page)
                continue
            if public:
                blocks = _merge_pdf_tables(blocks)
            tables = table_locators(blocks)
            section = initial_heading(blocks, tables, section, headings.get(physical_page))
            layout = []
            if tables:
                with suppress(KeyError, ValueError, RuntimeError):
                    # Reuse the text-only flags. Do not decode embedded page images.
                    layout = page.get_text(
                        "dict", flags=pymupdf.TEXTFLAGS_BLOCKS, sort=True,
                    )["blocks"]
            for i, (x0, y0, x1, y1, text, block, block_type) in enumerate(blocks):
                if block_type != 0 or not text.strip():
                    continue
                if i not in tables:
                    section = heading_of(text) or section
                locator = {
                    **tables.get(i, {}),
                    "kind": "pdf",
                    "page": physical_page,
                    "bbox": [x0, y0, x1, y1],
                    "rotation": page.rotation,
                    "block": block + 1,
                    "page_width": page.cropbox.width,
                    "page_height": page.cropbox.height,
                }
                pieces = _span_parts(text, locator, section)
                if i in tables and layout:
                    lines = locate_table_lines(layout, locator["bbox"], text)
                    for piece in pieces:
                        a, b = piece.locator["start"], piece.locator["end"]
                        bounds = [
                            [start - a, end - a, *box]
                            for start, end, *box in lines if start >= a and end <= b
                        ]
                        if bounds:
                            piece.locator["table_lines"] = bounds
                page_spans.extend(pieces)
                if public and len(spans) + len(page_spans) >= _MAX_PUBLIC_PDF_SPANS:
                    remaining = _MAX_PUBLIC_PDF_SPANS - len(spans)
                    spans.extend(page_spans[:remaining])
                    return ParsedSource(
                        spans, page_count, tuple(missing_pages), ("PDF_SPAN_LIMIT",), title
                    )
            if page_spans:
                spans.extend(page_spans)
            else:
                missing_pages.append(physical_page)
        issues: tuple[str, ...] = ("OCR_REQUIRED",) if not spans else ()
        if last_page < page_count:
            issues += ("PDF_PAGE_LIMIT",)
        return ParsedSource(spans, page_count, tuple(missing_pages), issues, title)


def parse_public_pdf(data: bytes) -> ParsedSource:
    """Read bounded page text from a public PDF without rendering or OCR."""
    try:
        return _extract_pdf(data, public=True)
    except (ValueError, RuntimeError, KeyError):
        return ParsedSource([], issues=("PARSE_FAILED",))


def _tag(name: str) -> str:
    return f"{_WORD_NS}{name}"


def _docx_paragraph(element: ET.Element) -> str:
    parts: list[str] = []
    for child in element.iter():
        if child.tag == _tag("t"):
            parts.append(child.text or "")
        elif child.tag == _tag("tab"):
            parts.append("\t")
        elif child.tag == _tag("br"):
            parts.append("\n")
    return "".join(parts)


def _extract_docx(data: bytes) -> ParsedSource:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        info = archive.getinfo("word/document.xml")
        if info.file_size > _MAX_OOXML_BYTES:
            return ParsedSource([], issues=("DOCX_BODY_TOO_LARGE",))
        root = ET.fromstring(archive.read(info))
    body = root.find(_tag("body"))
    if body is None:
        return ParsedSource([], issues=("DOCX_BODY_MISSING",))
    section = None
    paragraph = 0
    table = 0
    spans: list[ExtractedSpan] = []
    issues: set[str] = set()
    for element in body:
        if element.tag == _tag("p"):
            paragraph += 1
            text = _docx_paragraph(element)
            style = element.find(f"{_tag('pPr')}/{_tag('pStyle')}")
            outline = element.find(f"{_tag('pPr')}/{_tag('outlineLvl')}")
            if outline is not None or (
                style is not None and style.get(_tag("val"), "").lower().startswith("heading")
            ):
                section = text.strip() or section
            spans.extend(_span_parts(text, {"kind": "docx", "paragraph": paragraph}, section))
        elif element.tag == _tag("tbl"):
            table += 1
            for row, row_element in enumerate(element.findall(_tag("tr")), start=1):
                column = 1
                for cell in row_element.findall(_tag("tc")):
                    if cell.find(_tag("tbl")) is not None:
                        issues.add("DOCX_NESTED_TABLE")
                    text = "\n".join(_docx_paragraph(p) for p in cell.findall(_tag("p")))
                    if cell.find(f"{_tag('tcPr')}/{_tag('vMerge')}") is not None:
                        issues.add("DOCX_MERGED_CELL")
                    locator = {"kind": "docx", "table": table, "row": row, "column": column}
                    spans.extend(_span_parts(text, locator, section))
                    grid_span = cell.find(f"{_tag('tcPr')}/{_tag('gridSpan')}")
                    if grid_span is None:
                        column += 1
                    else:
                        issues.add("DOCX_MERGED_CELL")
                        column += max(1, int(grid_span.get(_tag("val"), "1")))
    return ParsedSource(spans, issues=tuple(sorted(issues)) or (() if spans else ("NO_TEXT",)))


def _text_blocks(text: str, markdown: bool) -> list[tuple[int, str, str | None]]:
    blocks: list[tuple[int, str, str | None]] = []
    section = None
    segment_start = 0
    offset = 0
    fence = ""
    if markdown:
        for line in text.splitlines(keepends=True):
            body = line.rstrip("\n")
            delimiter = _MARKDOWN_FENCE.match(body)
            if delimiter:
                marker = delimiter[1]
                if not fence:
                    fence = marker
                elif marker.startswith(fence) and not body[delimiter.end() :].strip():
                    fence = ""
            heading = _MARKDOWN_HEADING.fullmatch(body) if not fence else None
            if heading:
                for match in _PARAGRAPHS.finditer(text, segment_start, offset):
                    blocks.append((match.start(), match[0], section))
                section = heading[1].strip()
                blocks.append((offset + len(body) - len(body.lstrip()), body.strip(), section))
                segment_start = offset + len(line)
            offset += len(line)
    for match in _PARAGRAPHS.finditer(text, segment_start):
        blocks.append((match.start(), match[0], section))
    return blocks


def _extract_text(text: str, *, markdown: bool = False, kind: str = "text") -> ParsedSource:
    spans: list[ExtractedSpan] = []
    canonical = text.replace("\r\n", "\n").replace("\r", "\n").removeprefix("\ufeff")
    for paragraph, (start, body, section) in enumerate(_text_blocks(canonical, markdown), start=1):
        locator = {"kind": kind, "paragraph": paragraph}
        spans.extend(_span_parts(body, locator, section, start=start))
    return ParsedSource(spans, issues=() if spans else ("NO_TEXT",))


class _WebText(HTMLParser):
    _OMIT = {"head", "nav", "script", "style", "template", "noscript", "svg", "footer"}
    _HEADINGS = {f"h{level}" for level in range(1, 7)}
    _BLOCK = _HEADINGS | {
        "article",
        "blockquote",
        "br",
        "dd",
        "div",
        "dt",
        "hr",
        "li",
        "main",
        "p",
        "pre",
        "section",
        "td",
        "th",
        "tr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[tuple[str, str | None, str | None]] = []
        self._pending: list[str] = []
        self._omitted: list[str] = []
        self._section: str | None = None
        self._heading = False
        self._preserve = False
        self._anchor: str | None = None

    def flush(self) -> None:
        raw = "".join(self._pending)
        text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not self._preserve:
            text = " ".join(text.split())
        if text:
            if self._heading:
                self._section = text
            self.blocks.append((text, self._section, self._anchor))
        self._pending.clear()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._OMIT:
            if not self._omitted:
                self.flush()
            self._omitted.append(tag)
        if self._omitted:
            return
        if tag in self._BLOCK:
            self.flush()
        if tag in self._HEADINGS:
            self._heading = True
        if tag == "pre":
            self._preserve = True
        identifier = dict(attrs).get("id")
        if identifier and (tag in self._BLOCK or not self._pending):
            self._anchor = identifier

    def handle_endtag(self, tag: str) -> None:
        if self._omitted:
            if tag == self._omitted[-1]:
                self._omitted.pop()
            return
        if tag in self._BLOCK:
            self.flush()
        if tag in self._HEADINGS:
            self._heading = False
        if tag == "pre":
            self._preserve = False

    def handle_data(self, data: str) -> None:
        if not self._omitted:
            self._pending.append(data)


def parse_web(text: str, mime_type: str) -> ParsedSource:
    if mime_type == "text/plain":
        return _extract_text(text, kind="web")
    parser = _WebText()
    parser.feed(text)
    parser.close()
    parser.flush()
    spans: list[ExtractedSpan] = []
    offset = 0
    for paragraph, (body, section, anchor) in enumerate(parser.blocks, start=1):
        locator = {"kind": "web", "paragraph": paragraph, "anchor": anchor}
        spans.extend(_span_parts(body, locator, section, start=offset))
        offset += len(body) + 2  # Canonical HTML text joins consecutive blocks with two LFs.
    return ParsedSource(spans, issues=() if spans else ("NO_TEXT",))


def parse_document(data: bytes, extension: str) -> ParsedSource:
    """Return structured parse gaps as data and keep the original available."""
    try:
        if extension == ".pdf":
            return _extract_pdf(data)
        if extension == ".docx":
            return _extract_docx(data)
        if extension in {".md", ".txt"}:
            try:
                encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
                text = data.decode(encoding)
            except UnicodeDecodeError:
                text = data.decode("latin-1")
            if "\x00" in text:
                return ParsedSource([], issues=("BINARY_OR_UNKNOWN_TEXT_ENCODING",))
            return _extract_text(text, markdown=extension == ".md")
    except (ValueError, RuntimeError, KeyError, ET.ParseError, zipfile.BadZipFile):
        return ParsedSource([], issues=("PARSE_FAILED",))
    return ParsedSource([], issues=("UNSUPPORTED_FORMAT",))
