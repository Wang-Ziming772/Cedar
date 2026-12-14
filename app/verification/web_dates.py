"""Extract a page's declared publication date from its frozen HTML."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin

_SCHEMA_URLS = {"https://schema.org", "http://schema.org"}
_PUBLICATION_META = {"article:published_time", "datepublished", "dcterms.issued"}


def _is_schema_context(context: object) -> bool:
    if isinstance(context, dict):
        context = context.get("@vocab")
    return isinstance(context, str) and context.rstrip("/") in _SCHEMA_URLS


def _publication_day(value: str) -> date | None:
    if not re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}(?:$|[Tt ])", value):
        return None
    try:
        return (
            date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value).date()
        )
    except ValueError:
        return None


class _PublicationMetadata(HTMLParser):
    def __init__(self, url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.url = urldefrag(url).url
        self.candidates: dict[tuple[str, str, str], dict[str, str]] = {}
        self._script: list[str] | None = None
        self._body_started = False

    def _record(self, format_: str, property_: str, value: object) -> None:
        if not isinstance(value, str):
            return
        raw = value.strip()
        day = _publication_day(raw)
        if day is None:
            return
        candidate = {
            "date": day.isoformat(),
            "format": format_,
            "property": property_,
            "value": raw,
        }
        self.candidates.setdefault((format_, property_, raw), candidate)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "body":
            self._body_started = True
        elif tag == "script" and (
            (attributes.get("type") or "").split(";", 1)[0].strip().lower() == "application/ld+json"
        ):
            self._script = []
        elif tag == "meta" and not self._body_started:
            for key in ("property", "name", "itemprop"):
                property_ = (attributes.get(key) or "").strip().lower()
                if property_ in _PUBLICATION_META:
                    self._record("html-meta", f"{key}={property_}", attributes.get("content"))

    def handle_endtag(self, tag: str) -> None:
        if tag != "script" or self._script is None:
            return
        raw = "".join(self._script)
        self._script = None
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            return
        for node in data if isinstance(data, list) else [data]:
            if not isinstance(node, dict):
                continue
            schema = _is_schema_context(node.get("@context"))
            self._json_node(node, schema)
            graph = node.get("@graph")
            if isinstance(graph, list):
                for entity in graph:
                    self._json_node(entity, schema)

    def _json_node(self, node: object, inherited_schema: bool) -> None:
        if not isinstance(node, dict):
            return
        # A recommendation card may refer to another published article.
        reference = node.get("mainEntityOfPage") or node.get("url") or node.get("@id")
        if isinstance(reference, dict):
            reference = reference.get("@id") or reference.get("url")
        if isinstance(reference, str):
            try:
                if urldefrag(urljoin(self.url, reference)).url != self.url:
                    return
            except ValueError:
                return
        local_context = node.get("@context")
        schema = inherited_schema if local_context is None else _is_schema_context(local_context)
        if schema:
            self._record("json-ld", "datePublished", node.get("datePublished"))
        for namespace in sorted(_SCHEMA_URLS):
            property_ = f"{namespace}/datePublished"
            self._record("json-ld", property_, node.get(property_))

    def handle_data(self, data: str) -> None:
        if self._script is not None:
            self._script.append(data)


def web_publication_date(html: str, url: str) -> tuple[date | None, dict]:
    """Return a declaration with raw provenance, or leave an ambiguous date unset."""
    parser = _PublicationMetadata(url)
    parser.feed(html)
    parser.close()
    candidates = list(parser.candidates.values())
    if not candidates:
        return None, {}
    days = {candidate["date"] for candidate in candidates}
    resolved = date.fromisoformat(next(iter(days))) if len(days) == 1 else None
    return resolved, {
        "published_at": {
            "status": "declared" if resolved is not None else "conflict",
            "url": url,
            "candidates": candidates,
        }
    }
