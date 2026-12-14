"""Symbol-preserving technical identifiers, independent of the FTS tokenizer."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable

_IDENTIFIER = re.compile(
    r"(?<![a-z0-9_])(?:c(?:\+\+|#)(?:\d{2})?|"
    r"(?:[a-z0-9]+[._+:/-]){1,12}[a-z0-9]+(?:\(\))?|"
    r"[a-z_][a-z0-9_]*\(\)|v\d+|\d+(?:\.\d+)?[bmk])"
    r"(?![a-z0-9_]|[.+/-][a-z0-9])",
    re.ASCII,
)
_TABLE = re.compile(
    r"(?:\btable|表格?)\s*([a-z]?\d+(?:[.-]\d+)?|[ivxlcdm]{1,8})(?![a-z0-9])",
    re.ASCII,
)


def normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().translate(str.maketrans("‐‑‒–−", "-----"))


def identifiers(text: str) -> list[str]:
    text = normalized(text)
    tables = ["table " + m[1] for m in _TABLE.finditer(text)]
    names = [m[0] for m in _IDENTIFIER.finditer(text) if len(m[0]) <= 96]
    return list(dict.fromkeys(tables + names))[:12]


def exact_matcher(keys: list[str]) -> Callable[[str], int]:
    """Match the entire identifier, even next to Chinese text or punctuation."""
    patterns = []
    for key in keys:
        if key.startswith("table "):
            pattern = r"(?:\btable|表格?)\s*" + re.escape(key[6:]) + r"(?![a-z0-9]|[.-]\d)"
        else:
            pattern = r"(?<![a-z0-9_])" + re.escape(key) + r"(?![a-z0-9_]|[.+/-][a-z0-9])"
        patterns.append(re.compile(pattern, re.ASCII))

    def match(text: str) -> int:
        body = normalized(text)
        return sum(bool(pattern.search(body)) for pattern in patterns)

    return match
