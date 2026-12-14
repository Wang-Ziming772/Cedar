"""Web content normalizer — extract, clean, chunk, and canonicalize URLs."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import trafilatura

from app.core.config import settings

# ── Tracking / noise query parameters to strip ─────────────────────

_TRACKING_PARAMS: set[str] = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "fbclid", "gclid", "gclsrc", "dclid", "msclkid",
    "twclid", "igshid", "mc_cid", "mc_eid", "ref", "ref_src",
    "source", "campaign_id", "ad_id", "adgroup_id", "keyword",
    "yclid", "_ga", "_gl", "_openstat", "wickedid", "sc_campaign",
    "sc_channel", "sc_content", "sc_medium", "sc_outcome", "sc_geo",
    "sc_country", "vero_id", "vero_conv", "hsCtaTracking", "hsa_cam",
    "hsa_grp", "hsa_mt", "hsa_src", "hsa_ad", "hsa_acc", "hsa_net",
    "hsa_ver", "hsa_la", "hsa_ol", "hsa_kw",
}

# Control characters to strip (except common whitespace: \t \n \r space)
_CONTROL_RE = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]"
)


class WebContentNormalizer:
    """Extracts, normalises, chunks, and canonicalises web content."""

    # ── Main content extraction ────────────────────────────────────

    def extract_text(self, html: str, url: str = "") -> str:
        """Extract readable main content from HTML using trafilatura.

        Falls back to a naive tag-strip if trafilatura returns nothing.
        """
        result = trafilatura.extract(
            html,
            url=url,
            include_comments=False,
            include_tables=True,
            include_images=False,
            include_links=False,
            include_formatting=False,
            output_format="txt",
            favor_precision=True,
        )
        if result:
            return result.strip()

        # Fallback: strip tags naively
        return self._strip_tags(html)

    def _strip_tags(self, html: str) -> str:
        """Naive HTML tag removal fallback."""
        text = re.sub(r"<script[^>]*>.*?</script>", " ", html, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<style[^>]*>.*?</style>", " ", text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"&nbsp;", " ", text)
        text = re.sub(r"&amp;", "&", text)
        text = re.sub(r"&lt;", "<", text)
        text = re.sub(r"&gt;", ">", text)
        text = re.sub(r"&quot;", '"', text)
        text = re.sub(r"&#\d+;", " ", text)
        text = re.sub(r"\s+", " ", text)
        return text.strip()

    # ── Unicode normalisation and cleaning ─────────────────────────

    def normalize(self, text: str) -> str:
        """Normalise Unicode NFC, remove control chars, truncate.

        Steps:
        1. NFC normalisation
        2. Strip control characters (keep tab, newline, space)
        3. Collapse whitespace to single spaces (keep paragraph breaks)
        4. Truncate to settings.web_content_max_chars
        """
        # NFC
        text = unicodedata.normalize("NFC", text)

        # Remove control characters
        text = _CONTROL_RE.sub("", text)

        # Collapse multiple blank lines to double newline (keep para breaks)
        text = re.sub(r"\n\s*\n", "\n\n", text)
        text = re.sub(r"[^\S\n]+", " ", text)
        text = text.strip()

        # Truncate
        if len(text) > settings.web_content_max_chars:
            text = text[: settings.web_content_max_chars]

        return text

    # ── Paragraph-level chunking for LLM scoring ───────────────────

    def chunk_for_scoring(
        self, text: str, max_chars: int | None = None,
    ) -> list[str]:
        """Split text into paragraph-level chunks for LLM relevance scoring.

        Splits on paragraph breaks (double newline), then merges small
        chunks to approach max_chars. Each chunk is <= max_chars.
        """
        max_chars = max_chars or settings.web_scoring_chunk_chars
        paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
        if not paragraphs:
            return []

        chunks: list[str] = []
        current: list[str] = []
        current_len = 0

        for para in paragraphs:
            para_len = len(para)
            if current_len + para_len <= max_chars:
                current.append(para)
                current_len += para_len + 2  # +2 for the \n\n separator
            else:
                if current:
                    chunks.append("\n\n".join(current))
                # If a single paragraph exceeds max_chars, split it further
                if para_len > max_chars:
                    # Hard split on sentence boundaries within single long paragraph
                    sub_parts = self._split_long_para(para, max_chars)
                    chunks.extend(sub_parts)
                    current = []
                    current_len = 0
                else:
                    current = [para]
                    current_len = para_len + 2

        if current:
            chunks.append("\n\n".join(current))

        return chunks

    def _split_long_para(self, para: str, max_chars: int) -> list[str]:
        """Split a very long paragraph on sentence boundaries."""
        sentences = re.split(r"(?<=[.!?])\s+", para)
        chunks: list[str] = []
        current: list[str] = []
        current_len = 0

        for sent in sentences:
            sent_len = len(sent)
            if current_len + sent_len <= max_chars:
                current.append(sent)
                current_len += sent_len + 1
            else:
                if current:
                    chunks.append(" ".join(current))
                if sent_len > max_chars:
                    # Final fallback: hard split at max_chars
                    for i in range(0, sent_len, max_chars):
                        chunks.append(sent[i:i + max_chars])
                    current = []
                    current_len = 0
                else:
                    current = [sent]
                    current_len = sent_len + 1

        if current:
            chunks.append(" ".join(current))

        return chunks

    # ── URL canonicalisation ───────────────────────────────────────

    def canonicalize_url(self, url: str) -> str:
        """Canonicalise a URL: lowercase scheme+host, remove default ports,
        sort query params, strip tracking params (utm_*, fbclid, etc.).
        """
        parsed = urlparse(str(url))

        # Lowercase scheme and host
        scheme = parsed.scheme.lower()
        netloc = parsed.netloc.lower()

        # Remove default ports
        if scheme == "http" and netloc.endswith(":80"):
            netloc = netloc[:-3]
        elif scheme == "https" and netloc.endswith(":443"):
            netloc = netloc[:-4]

        # Path: keep as-is but remove trailing slash for root
        path = parsed.path
        if path == "":
            path = "/"

        # Query: parse, strip tracking params, sort
        params = parse_qs(parsed.query, keep_blank_values=False)
        cleaned: dict[str, list[str]] = {}
        for key, values in params.items():
            if key.lower() not in _TRACKING_PARAMS:
                cleaned[key] = values

        query = urlencode(sorted(cleaned.items()), doseq=True) if cleaned else ""

        # Fragment: drop (not meaningful for search results)
        return urlunparse((scheme, netloc, path, parsed.params, query, ""))
