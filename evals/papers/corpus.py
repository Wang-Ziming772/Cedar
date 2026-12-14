"""Reproduce a pinned set of public PDFs, with no private database access."""

from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

from app.ingestion.source_parser import ExtractedSpan, ParsedSource, parse_document

HERE = Path(__file__).parent
MANIFEST = json.loads((HERE / "manifest.json").read_text(encoding="utf-8"))
GOLD = HERE / "cases.jsonl"
EXTENSION = HERE / "extension.json"
EXTRA = json.loads(EXTENSION.read_text(encoding="utf-8"))
LIBRARY = {**MANIFEST, **EXTRA["papers"]}
if len(LIBRARY) != len(MANIFEST) + len(EXTRA["papers"]):
    raise ValueError("Duplicate paper keys across evaluations")
DEFAULT_CACHE = HERE.parents[1] / "tmp" / "research-accept" / "papers"
MAX_BYTES = 16 * 1024 * 1024


def sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def clean(text: str) -> str:
    """Normalize typography only. Page and exact character range stay mandatory."""
    return " ".join(unicodedata.normalize("NFKC", text).split())


def cases(split: str = "all") -> list[dict[str, Any]]:
    if split == "extension":
        return EXTRA["cases"]
    rows = [json.loads(line) for line in GOLD.read_text(encoding="utf-8").splitlines()]
    return [r for r in rows if split == "all" or MANIFEST[r["paper"]]["split"] == split]


def source(name: str) -> str:
    version = LIBRARY[name]["arxiv"]
    if not re.fullmatch(r"\d{4}\.\d{4,5}v[1-9]\d*", version):
        raise ValueError(name)
    return "https://arxiv.org/pdf/" + version


def fetch(cache: Path, *, extension: bool = False) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    for name, item in (EXTRA["papers"] if extension else MANIFEST).items():
        path = cache / f"{name}.pdf"
        if path.exists():
            if sha(path.read_bytes()) != item["sha256"]:
                raise ValueError(f"{path} is not the pinned PDF. Kept the existing file.")
            continue
        request = Request(source(name), headers={"User-Agent": "Cedar-Research-Eval/1.0"})
        with urlopen(request, timeout=40) as response:
            data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES or sha(data) != item["sha256"]:
            raise ValueError(f"Hash mismatch for {name}, recheck the exact arXiv revision.")
        with path.open("xb") as handle:
            handle.write(data)
        time.sleep(3.2)


@dataclass
class OriginalPage:
    """Map the original y-sorted annotation offsets through the same PDF blocks."""

    text: str
    offsets: list[tuple[int, int, int]]

    @classmethod
    def from_spans(cls, spans: list[ExtractedSpan]) -> OriginalPage:
        # Use physical bounds, stable block number and within-block offset.
        # Model outputs and gold labels play no part in selecting the order.
        parts = [clean(span.text) for span in spans]
        starts = []
        cursor = 0
        for part in parts:
            starts.append(cursor)
            cursor += len(part) + 1

        def coords(i: int):
            loc = spans[i].locator
            x0, _, _, y1 = loc["bbox"]
            return y1, x0, loc["block"], loc["start"]

        original = []
        offsets = []
        cursor = 0
        for i in sorted(range(len(spans)), key=coords):
            original.append(parts[i])
            offsets.append((cursor, cursor + len(parts[i]), starts[i]))
            cursor += len(parts[i]) + 1
        return cls(" ".join(original), offsets)

    def relocate(self, start: int, end: int, current: str) -> tuple[int, int] | None:
        # Offset translation must be constant throughout the anchor. A broken
        # multi-block range stays in the denominator but scores no match.
        deltas = {new - old for old, stop, new in self.offsets if start < stop and old < end}
        if len(deltas) != 1:
            return None
        delta = deltas.pop()
        if current[start + delta : end + delta] != self.text[start:end]:
            return None
        return start + delta, end + delta


@dataclass
class Paper:
    name: str
    path: Path
    parsed: ParsedSource
    pages: dict[int, str]
    originals: dict[int, OriginalPage] = field(default_factory=dict)

    @classmethod
    def load(cls, cache: Path, name: str) -> Paper:
        spec = LIBRARY[name]
        path = cache / (name + ".pdf")
        data = path.read_bytes()
        if sha(data) != spec["sha256"]:
            raise ValueError(f"Hash mismatch for {name}")
        parsed = parse_document(data, ".pdf")
        if parsed.page_count != spec["pages"]:
            raise ValueError(f"Page count mismatch for {name}")
        grouped: dict[int, list[ExtractedSpan]] = defaultdict(list)
        for span in parsed.spans:
            grouped[span.locator["page"]].append(span)
        pages = {p: clean(" ".join(s.text for s in spans)) for p, spans in grouped.items()}
        originals = {p: OriginalPage.from_spans(spans) for p, spans in grouped.items()}
        return cls(name, path, parsed, pages, originals)

    def mapped(self, page: int, start: int, end: int) -> tuple[int, int] | None:
        if page not in self.originals:
            return start, end
        return self.originals[page].relocate(start, end, self.pages[page])

    def check(self, case: dict) -> list[str]:
        if case["paper"] != self.name:
            raise ValueError(case["id"])
        anchors = []
        for page, start, stop, checksum in case["evidence"]:
            reference = self.originals[page].text if page in self.originals else self.pages[page]
            original = reference[start:stop]
            if not original or sha(original.encode()) != checksum:
                raise ValueError(f"Anchor drift {case['id']} page {page}, chars {start}–{stop}")
            anchors.append(original)
        return anchors

    def matches(self, case: dict, *, page: int, text: str) -> set[int]:
        """Reject repeated text without a locator. Never credit a matching number alone."""
        page_text = self.pages.get(page, "")
        body = clean(text)
        if not body:
            return set()
        left = page_text.find(body)
        if left < 0 or page_text.find(body, left + 1) >= 0:
            return set()
        return {
            i
            for i, (pg, start, end, _) in enumerate(case["evidence"])
            if pg == page
            and (target := self.mapped(pg, start, end)) is not None
            and left <= target[0] < target[1] <= left + len(body)
        }

    async def chunks(self) -> list[dict]:
        from app.ingestion.loaders import PDFLoader
        from app.ingestion.splitter import ChunkSplitter

        chunks = ChunkSplitter().split_pages(await PDFLoader().load(self.path))
        return [
            {
                "content": c["text"],
                "token_count": c["token_count"],
                "section": c.get("section"),
                "page": c["page"],
                "chunk_index": c["chunk_index"],
            }
            for c in chunks
        ]


def check(cache: Path, *, extension: bool = False) -> dict:
    rows = cases("extension" if extension else "all")
    if len({case["id"] for case in rows}) != len(rows):
        raise ValueError("Duplicate case id")
    stats = {}
    manifest = EXTRA["papers"] if extension else MANIFEST
    if set(manifest) != {row["paper"] for row in rows}:
        raise ValueError("Case/paper mismatch")
    for name, item in manifest.items():
        paper = Paper.load(cache, name)
        subset = [case for case in rows if case["paper"] == name]
        anchors = sum(len(paper.check(case)) for case in subset)
        positives = sum(bool(case["evidence"]) for case in subset)
        if (len(subset), positives) != ((4, 3) if extension else (5, 4)):
            raise ValueError(name)
        stats[name] = {
            "split": item["split"],
            "pages": item["pages"],
            "positive": positives,
            "negative": len(subset) - positives,
            "anchors": anchors,
            "relocated": sum(
                paper.mapped(p, a, b) not in (None, (a, b))
                for row in subset
                for p, a, b, _ in row["evidence"]
            ),
            "discontinuous": sum(
                paper.mapped(p, a, b) is None for row in subset for p, a, b, _ in row["evidence"]
            ),
            "missing_pages": list(paper.parsed.missing_pages),
        }
    return {"cases_sha256": sha((EXTENSION if extension else GOLD).read_bytes()), "papers": stats}
