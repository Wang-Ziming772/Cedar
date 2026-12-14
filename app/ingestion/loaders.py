"""Document loader factory with format-specific loaders.

Each loader extracts text from a document file and returns a list of segments.
Each segment is a dict with keys: text, page (1-indexed int or None), section (str or None).
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Protocol

from app.core.errors import OcrRequiredError, UnsupportedFileTypeError
from app.ingestion.pdf_layout import page_outline, page_segment, reading_order

# ── Magic byte signatures ──────────────────────────────────────────

_MAGIC_SIGNATURES: dict[str, list[bytes]] = {
    ".pdf": [b"%PDF"],
    ".docx": [b"PK\x03\x04"],
    ".md": [],
    ".txt": [],
}

# MIME → extension map
_MIME_TO_EXT = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "text/markdown": ".md",
    "text/plain": ".txt",
    "text/x-markdown": ".md",
}


def validate_file_signature(file_path: Path, extension: str) -> None:
    """Check magic bytes match the expected file format.

    Raises UnsupportedFileTypeError if the signature doesn't match.
    """
    expected = _MAGIC_SIGNATURES.get(extension.lower())
    if expected is None:
        return  # unknown formats skipped
    if not expected:
        return  # no signature check for .md/.txt

    try:
        with open(file_path, "rb") as f:
            header = f.read(max(len(sig) for sig in expected))
    except OSError as exc:
        raise UnsupportedFileTypeError(f"Cannot read file: {file_path.name}") from exc

    if not any(header.startswith(sig) for sig in expected):
        raise UnsupportedFileTypeError(
            f"File signature does not match expected format for {extension}"
        )


def extension_for_mime(mime_type: str) -> str | None:
    """Map a MIME type to the supported extension, or None if unsupported."""
    return _MIME_TO_EXT.get(mime_type)


# ── Loader protocol ─────────────────────────────────────────────────

class DocumentLoader(Protocol):
    """Protocol for document loaders."""

    async def load(self, file_path: Path) -> list[dict]:
        """Extract text segments from *file_path*.

        Returns list of dicts: {"text": str, "page": int|None, "section": str|None}
        """
        ...


# ── PDF loader ──────────────────────────────────────────────────────

class PDFLoader:
    """Load PDF documents page by page using pymupdf (fitz).

    Raises OcrRequiredError if ALL pages have no extractable text.
    Detects encrypted PDFs.
    """

    async def load(self, file_path: Path) -> list[dict]:
        return await asyncio.to_thread(self._pages, file_path)

    @staticmethod
    def _pages(file_path: Path) -> list[dict]:
        import fitz  # pymupdf

        try:
            doc = fitz.open(str(file_path))
        except Exception as exc:
            msg = str(exc).lower()
            if "encrypted" in msg or "password" in msg:
                raise OcrRequiredError(
                    "PDF is encrypted and cannot be processed."
                ) from exc
            raise UnsupportedFileTypeError(f"Failed to open PDF: {exc}") from exc

        if doc.is_encrypted:
            doc.close()
            raise OcrRequiredError("PDF is encrypted and cannot be processed.")

        segments: list[dict] = []
        any_text_found = False

        try:
            try:
                headings = page_outline(doc.get_toc())
            except (RuntimeError, ValueError):
                headings = {}
            section = None
            for page_idx, page in enumerate(doc, 1):
                try:
                    blocks = reading_order(
                        page.get_text("blocks", sort=True), page.cropbox.width, page.rotation
                    )
                except (RuntimeError, ValueError):
                    blocks = []
                segment, section = page_segment(blocks, page_idx, section, headings.get(page_idx))
                if segment["text"]:
                    any_text_found = True
                segments.append(segment)
        finally:
            doc.close()

        if not any_text_found:
            raise OcrRequiredError(
                "PDF has no extractable text on any page — OCR required."
            )

        return segments


# ── DOCX loader ─────────────────────────────────────────────────────

class DocxLoader:
    """Load DOCX documents using docx2txt.

    Returns a single segment with the full text split by paragraphs.
    """

    async def load(self, file_path: Path) -> list[dict]:
        import docx2txt

        text = docx2txt.process(str(file_path))

        # Split by blank-line-separated paragraphs, preserving internal structure
        paragraphs = re.split(r"\n\s*\n", text) if text else []
        full_text = "\n\n".join(p.strip() for p in paragraphs if p.strip())

        if not full_text:
            return []
        return [{"text": full_text, "page": None, "section": None}]


# ── Text loader (.md / .txt) ───────────────────────────────────────

class TextLoader:
    """Load plain text (.txt) and Markdown (.md) files.

    For Markdown, detect ATX headings (#) for section metadata.
    """

    def __init__(self, extension: str) -> None:
        self._extension = extension.lower()
        self._is_markdown = self._extension == ".md"

    async def load(self, file_path: Path) -> list[dict]:
        try:
            content = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            # Fall back to latin-1
            content = file_path.read_text(encoding="latin-1")

        if not content.strip():
            return []

        if self._is_markdown:
            return self._split_markdown(content)
        else:
            # Plain text: single segment
            return [{
                "text": content.strip(),
                "page": None,
                "section": None,
            }]

    @staticmethod
    def _split_markdown(content: str) -> list[dict]:
        """Split markdown on ATX headings, using the heading as section name."""
        # Pattern: line starting with 1-6 #'s followed by space and heading text
        heading_pattern = re.compile(r"^(#{1,6})\s+(.+)$", re.MULTILINE)

        # Find all heading positions
        splits: list[tuple[int, str]] = []  # (start_pos, section_name)
        for match in heading_pattern.finditer(content):
            start = match.start()
            section_name = match.group(2).strip()
            splits.append((start, section_name))

        if not splits:
            return [{"text": content.strip(), "page": None, "section": None}]

        segments: list[dict] = []
        preface = content[:splits[0][0]].strip()
        if preface:
            segments.append({"text": preface, "page": None, "section": None})

        for i, (pos, section) in enumerate(splits):
            next_pos = splits[i + 1][0] if i + 1 < len(splits) else len(content)
            text = content[pos:next_pos].strip()
            if text:
                segments.append({
                    "text": text,
                    "page": None,
                    "section": section,
                })

        return segments


# ── Loader Factory ──────────────────────────────────────────────────

_LOADER_REGISTRY: dict[str, type[DocumentLoader]] = {
    ".pdf": PDFLoader,
    ".docx": DocxLoader,
    ".md": TextLoader,
    ".txt": TextLoader,
}


SUPPORTED_EXTENSIONS: set[str] = {".pdf", ".docx", ".md", ".txt"}


class LoaderFactory:
    """Get the appropriate loader for a given mime type or file extension."""

    @staticmethod
    def get_loader(mime_type: str | None = None, extension: str | None = None) -> DocumentLoader:
        """Return a loader instance for the given format.

        Args:
            mime_type: The MIME type of the file.
            extension: The file extension (including dot, e.g. ".pdf").

        Returns:
            A DocumentLoader instance.

        Raises:
            UnsupportedFileTypeError: If the format is not supported.
        """
        ext = extension.lower() if extension else None
        if ext is None and mime_type:
            ext = _MIME_TO_EXT.get(mime_type)

        if ext is None or ext not in _LOADER_REGISTRY:
            raise UnsupportedFileTypeError(
                f"Unsupported file format: {mime_type or extension}"
            )

        loader_cls = _LOADER_REGISTRY[ext]
        if loader_cls is TextLoader:
            return TextLoader(ext)
        return loader_cls()
