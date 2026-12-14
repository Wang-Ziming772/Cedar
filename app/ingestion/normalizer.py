"""Text normalization pipeline (§9.3).

Normalizes raw extracted text before chunking:
1. Line-ending normalization
2. Remove invisible control characters
3. Strip trailing whitespace per line
4. Compress blank lines
5. Unicode NFC normalization
6. SHA-256 computation
7. Token estimation

Does NOT: lowercase, remove punctuation, or segment Chinese.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata

# Characters to strip completely (NUL and invisible controls except \n \t)
_CONTROL_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]"
)

# Three or more consecutive blank lines → two blank lines
_BLANK_LINE_RE = re.compile(r"\n{3,}")


def normalize_text(text: str) -> str:
    """Apply the full normalization pipeline to *text*.

    Returns the normalized string.
    """
    if not text:
        return ""

    # 1. Convert \r\n and \r to \n
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    # 2. Remove NUL and invisible control characters (keep \n and \t)
    text = _CONTROL_RE.sub("", text)

    # 3. Strip trailing whitespace from each line
    lines = text.split("\n")
    lines = [line.rstrip() for line in lines]
    text = "\n".join(lines)

    # 4. Compress 3+ consecutive blank lines to 2
    text = _BLANK_LINE_RE.sub("\n\n", text)

    # 5. Unicode NFC normalization
    text = unicodedata.normalize("NFC", text)

    return text


def compute_sha256(text: str) -> str:
    """Compute SHA-256 hex digest of *text*."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def estimate_tokens(text: str) -> int:
    """Estimate token count using character-based heuristic.

    Uses len(text) / 3.5 as a rough approximation for mixed CJK/English content.
    CJK characters are typically 1-2 tokens per character, English ~0.25 tokens/char.
    """
    if not text:
        return 0
    return max(1, int(len(text) / 3.5))
