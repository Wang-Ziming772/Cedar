"""Recursive character text splitter for chunking (§9.2).

Splits text into overlapping chunks with configurable size and overlap.
Each chunk carries metadata: page number, section name, chunk index.
"""

from __future__ import annotations

import re
from bisect import bisect_right

from app.core.config import settings
from app.ingestion.normalizer import compute_sha256, estimate_tokens, normalize_text

# Separators in priority order — try larger semantic breaks first
_DEFAULT_SEPARATORS = ["\n\n", "\n", "。", "！", "？", ". ", " ", ""]

# Characters that indicate valid CJK or alphabetic content
_VALID_CONTENT_RE = re.compile(
    r"[一-鿿぀-ゟ゠-ヿ"  # CJK
    r"가-힯"  # Korean
    r"a-zA-Z0-9]"  # Latin alphanumeric
)


def _discard_chunk(text: str) -> bool:
    """Return True if the chunk should be discarded."""
    stripped = text.strip()
    if not stripped:
        return True
    return (
        len(stripped) < settings.min_chunk_chars
        and not _VALID_CONTENT_RE.search(stripped)
    )


class ChunkSplitter:
    """Splits normalized text into overlapping chunks."""

    def __init__(
        self,
        chunk_size: int | None = None,
        chunk_overlap: int | None = None,
        separators: list[str] | None = None,
    ) -> None:
        from langchain_text_splitters import RecursiveCharacterTextSplitter

        self._chunk_size = chunk_size or settings.chunk_size
        self._chunk_overlap = chunk_overlap or settings.chunk_overlap
        self._separators = separators or _DEFAULT_SEPARATORS
        self._splitter = RecursiveCharacterTextSplitter(
            chunk_size=self._chunk_size,
            chunk_overlap=self._chunk_overlap,
            separators=self._separators,
            keep_separator=True,
            is_separator_regex=False,
            length_function=len,
            strip_whitespace=True,
        )

    # ── Public API ──────────────────────────────────────────────

    def split_pages(
        self,
        segments: list[dict],
    ) -> list[dict]:
        """Split PDF-style segments, never crossing page boundaries.

        Each segment must have ``text``, ``page``, and ``section`` keys.
        """
        return self.split_segments(segments)

    def split_segments(self, segments: list[dict]) -> list[dict]:
        """Split multiple logical segments with document-wide chunk indexes."""
        chunks: list[dict] = []
        for segment in segments:
            text = normalize_text(segment["text"])
            ranges = segment.get("section_ranges", ())
            cursor = 0
            for chunk_text in self._splitter.split_text(text):
                section = segment.get("section")
                if ranges:
                    # A chunk spanning two headings has no single section. Keep the
                    # text intact and leave its label empty instead of guessing.
                    section = None
                    start = text.find(chunk_text, cursor)
                    if start >= 0:
                        cursor = start + 1
                        index = bisect_right(ranges, start, key=lambda r: r[0]) - 1
                        if index >= 0 and start + len(chunk_text) <= ranges[index][1]:
                            section = ranges[index][2]
                if not _discard_chunk(chunk_text):
                    chunks.append(
                        self._make_chunk(
                            chunk_text,
                            segment.get("page"),
                            section,
                            len(chunks),
                        )
                    )
        for index, chunk in enumerate(chunks):
            chunk["chunk_index"] = index
        return chunks

    def split_text(
        self,
        text: str,
        *,
        page: int | None = None,
        section: str | None = None,
    ) -> list[dict]:
        """Split a single body of text (DOCX, TXT, MD).

        For Markdown, *section* may be set per segment before calling.
        """
        return self.split_segments([
            {"text": text, "page": page, "section": section}
        ])

    # ── Internal recursive split ────────────────────────────────

    def _split_into_chunks(
        self,
        text: str,
        page: int | None,
        section: str | None,
        chunks: list[dict],
    ) -> None:
        """Recursively split *text* using separator priority."""
        if not text:
            return

        # Find the best separator to use
        sep = self._choose_separator(text)
        if sep == "":
            # Character-level split
            self._emit_chunks(text, page, section, chunks)
            return

        splits = self._split_with_separator(text, sep)
        for part in splits:
            # If part fits within chunk_size, emit; otherwise recurse
            if self._text_fits(part):
                self._emit_chunks(part, page, section, chunks)
            else:
                self._split_into_chunks(part, page, section, chunks)

    def _choose_separator(self, text: str) -> str:
        """Pick the highest-priority separator that appears in *text*."""
        for sep in self._separators:
            if sep in text:
                return sep
        return ""

    def _split_with_separator(self, text: str, sep: str) -> list[str]:
        """Split on *sep*, preserving the separator in each piece for
        semantic separators like newlines (append sep back).

        For empty-string separator we just return individual characters —
        but that case is handled at the character level.
        """
        if sep == "":
            return list(text)

        parts = text.split(sep)
        # Re-attach separator to each part except the last so that
        # chunks don't lose paragraph/line boundaries.
        result: list[str] = []
        for i, part in enumerate(parts):
            if i < len(parts) - 1 and sep:
                result.append(part + sep)
            elif part:
                result.append(part)
        return [r for r in result if r]

    def _text_fits(self, text: str) -> bool:
        """Check whether *text* falls within chunk_size."""
        return len(text) <= self._chunk_size

    def _emit_chunks(
        self,
        text: str,
        page: int | None,
        section: str | None,
        chunks: list[dict],
    ) -> None:
        """Emit overlapping character-level chunks from *text*.

        Uses a sliding window with chunk_overlap.
        Respects chunk_size as a hard max — any single piece that
        made it here already fits.
        """
        if not text:
            return

        # If text is short enough, emit as single chunk
        if len(text) <= self._chunk_size:
            if not _discard_chunk(text):
                chunks.append(self._make_chunk(text, page, section, len(chunks)))
            return

        # Sliding window
        step = self._chunk_size - self._chunk_overlap
        if step <= 0:
            step = 1  # safety

        pos = 0
        while pos < len(text):
            chunk_text = text[pos:pos + self._chunk_size]
            if not _discard_chunk(chunk_text):
                chunks.append(self._make_chunk(chunk_text, page, section, len(chunks)))
            pos += step
            if pos >= len(text):
                break

    # ── Helpers ─────────────────────────────────────────────────

    @staticmethod
    def _make_chunk(
        text: str,
        page: int | None,
        section: str | None,
        chunk_index: int,
    ) -> dict:
        return {
            "text": text,
            "content_sha256": compute_sha256(text),
            "token_count": estimate_tokens(text),
            "page": page,
            "section": section,
            "chunk_index": chunk_index,
        }
