"""Deterministic web-evidence preview and relevance helpers."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal
from urllib.parse import urlparse

from app.llm.token_budget import document_heading

SourceQuality = Literal[
    "official",
    "first_party_platform",
    "reputable_third_party",
    "unknown",
]

_OFFICIAL_DOMAIN_REGISTRY: dict[str, frozenset[str]] = {
    "deepseek": frozenset({"deepseek.com", "api-docs.deepseek.com"}),
    "kimi": frozenset({"kimi.com", "moonshot.cn", "platform.moonshot.cn"}),
    "moonshot": frozenset({"kimi.com", "moonshot.cn", "platform.moonshot.cn"}),
    "月之暗面": frozenset({"kimi.com", "moonshot.cn", "platform.moonshot.cn"}),
}
_FIRST_PARTY_URL_REGISTRY: dict[str, frozenset[str]] = {
    "deepseek": frozenset({"https://github.com/deepseek-ai"}),
    "kimi": frozenset({"https://github.com/MoonshotAI"}),
    "moonshot": frozenset({"https://github.com/MoonshotAI"}),
    "月之暗面": frozenset({"https://github.com/MoonshotAI"}),
}
_REPUTABLE_THIRD_PARTY_DOMAINS = frozenset(
    {"reuters.com", "apnews.com", "nature.com", "science.org"}
)


def _valid_public_url(value: object) -> bool:
    parsed = urlparse(str(value or ""))
    return parsed.scheme in {"http", "https"} and bool(parsed.hostname)


def _query_terms(queries: Sequence[str]) -> list[str]:
    terms: list[str] = []
    for query in queries:
        normalized = " ".join(str(query).casefold().split())
        if normalized:
            terms.append(normalized)
        terms.extend(
            token
            for token in re.findall(r"[\w\-\.]+|[\u3400-\u9fff]{2,}", normalized)
            if len(token) >= 2
        )
    return list(dict.fromkeys(terms))


def build_web_preview(
    evidence: Mapping[str, Any],
    queries: Sequence[str],
    *,
    char_limit: int,
) -> str:
    """Return a bounded query-relevant snippet for grading and generation."""
    if char_limit <= 0:
        return ""
    snippet = str(evidence.get("snippet") or "").strip()
    if snippet:
        return snippet[:char_limit]

    content = str(evidence.get("content") or "").strip()
    if not content:
        return ""
    folded = content.casefold()
    hit_positions = [
        folded.find(term)
        for term in _query_terms(queries)
        if folded.find(term) >= 0
    ]
    if not hit_positions:
        return content[:char_limit]

    hit = min(hit_positions)
    start = max(0, hit - char_limit // 3)
    end = min(len(content), start + char_limit)
    start = max(0, end - char_limit)
    return content[start:end]


def is_relevant_web_evidence(
    evidence: Mapping[str, Any],
    queries: Sequence[str],
    *,
    provider_score_threshold: float,
) -> bool:
    """Apply the Stage A reproducible minimum relevance gate."""
    if not _valid_public_url(evidence.get("url")):
        return False
    if not build_web_preview(evidence, queries, char_limit=512).strip():
        return False
    query_matches = {str(item).casefold() for item in evidence.get("query_matches", [])}
    has_query_match = any(str(query).casefold() in query_matches for query in queries)
    try:
        provider_score = float(evidence.get("provider_score") or 0.0)
    except (TypeError, ValueError):
        provider_score = 0.0
    return has_query_match or provider_score >= provider_score_threshold


def _normalized_host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").encode("idna").decode().casefold()
    except (UnicodeError, ValueError):
        return ""


def _host_matches(host: str, domain: str) -> bool:
    normalized = domain.strip(".").casefold()
    return bool(normalized) and (host == normalized or host.endswith(f".{normalized}"))


def _url_is_within_prefix(url: str, prefix: str) -> bool:
    parsed = urlparse(url)
    expected = urlparse(prefix)
    if not parsed.hostname or not expected.hostname:
        return False
    if parsed.hostname.casefold() != expected.hostname.casefold():
        return False
    expected_path = expected.path.rstrip("/").casefold()
    path = parsed.path.rstrip("/").casefold()
    return path == expected_path or path.startswith(f"{expected_path}/")


def classify_source_quality(
    url: str,
    *,
    official_domains: Collection[str],
    verified_first_party_urls: Collection[str] = (),
) -> SourceQuality:
    """Classify provenance without trusting page text or substring domains."""
    host = _normalized_host(url)
    if not host:
        return "unknown"
    if any(_host_matches(host, domain) for domain in official_domains):
        return "official"
    if any(_url_is_within_prefix(url, prefix) for prefix in verified_first_party_urls):
        return "first_party_platform"
    if any(_host_matches(host, domain) for domain in _REPUTABLE_THIRD_PARTY_DOMAINS):
        return "reputable_third_party"
    return "unknown"


def detect_official_requirement(question: str) -> bool:
    """Recognize explicit official-only source constraints."""
    normalized = " ".join(question.casefold().split())
    chinese = re.search(
        r"(?:只|仅)(?:使用|根据|采用|看)?[^。！？]{0,12}(?:官方|官网)"
        r"|(?:官方|官网)[^。！？]{0,12}(?:唯一|仅有的)来源",
        normalized,
    )
    official_source = (
        r"official\s+(?:(?:web|online)\s+)?(?:sources?|websites?|sites?|documentation|docs?)"
    )
    english = re.search(
        rf"\bonly\s+(?:(?:use|cite|consult|check)\s+)?(?:the\s+)?{official_source}\b"
        rf"|\b{official_source}\s+(?:only|exclusively|as\s+the\s+(?:sole|only)\s+source)\b",
        normalized,
    )
    return bool(chinese or english)


def official_domains_for_question(question: str) -> set[str]:
    """Resolve only subjects present in the version-controlled registry."""
    normalized = question.casefold()
    domains: set[str] = set()
    for subject, registered in _OFFICIAL_DOMAIN_REGISTRY.items():
        if subject in normalized:
            domains.update(registered)
    return domains


def verified_first_party_urls_for_question(question: str) -> set[str]:
    """Resolve verified platform identities for known subjects only."""
    normalized = question.casefold()
    urls: set[str] = set()
    for subject, registered in _FIRST_PARTY_URL_REGISTRY.items():
        if subject in normalized:
            urls.update(registered)
    return urls


def is_qualifying_official_source(evidence: Mapping[str, Any]) -> bool:
    """Treat a verified first-party platform identity as an official source.

    GitHub itself is not an official domain, but a version-controlled registry
    entry for the vendor's exact organization is strong enough to satisfy an
    explicit official-only request.
    """
    return evidence.get("source_quality") in {"official", "first_party_platform"}


@dataclass(frozen=True, slots=True)
class EvidenceRuntimeFacts:
    web_search_performed: bool
    total_doc: int
    total_web: int
    kept_doc: int
    kept_web: int
    kept_official: int
    official_requirement_met: bool
    freshness_covered: bool
    evidence_conflict: bool = False
    web_search_failed: bool = False

    def as_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, value: Mapping[str, object] | None) -> EvidenceRuntimeFacts:
        raw = value or {}
        def count(name: str) -> int:
            candidate = raw.get(name, 0)
            if isinstance(candidate, bool):
                return int(candidate)
            if isinstance(candidate, (int, float, str)):
                try:
                    return int(candidate)
                except (TypeError, ValueError):
                    return 0
            return 0

        return cls(
            web_search_performed=bool(raw.get("web_search_performed", False)),
            total_doc=count("total_doc"),
            total_web=count("total_web"),
            kept_doc=count("kept_doc"),
            kept_web=count("kept_web"),
            kept_official=count("kept_official"),
            official_requirement_met=bool(raw.get("official_requirement_met", True)),
            freshness_covered=bool(raw.get("freshness_covered", False)),
            evidence_conflict=bool(raw.get("evidence_conflict", False)),
            web_search_failed=bool(raw.get("web_search_failed", False)),
        )


def build_runtime_facts_block(facts: EvidenceRuntimeFacts) -> str:
    """Expose only bounded retrieval facts to answer generation."""
    lines = [
        f"web_search_performed={str(facts.web_search_performed).lower()}",
        f"total_doc={facts.total_doc}",
        f"total_web={facts.total_web}",
        f"kept_doc={facts.kept_doc}",
        f"kept_web={facts.kept_web}",
        f"kept_official={facts.kept_official}",
        f"official_requirement_met={str(facts.official_requirement_met).lower()}",
        f"freshness_covered={str(facts.freshness_covered).lower()}",
        f"evidence_conflict={str(facts.evidence_conflict).lower()}",
        f"web_search_failed={str(facts.web_search_failed).lower()}",
    ]
    if facts.web_search_failed:
        lines.append("用户可见说明：网络检索尝试失败，本次请求未采用网络证据。")
    elif facts.web_search_performed and not facts.official_requirement_met:
        lines.append("用户可见说明：已完成网络检索，但未找到符合要求的官方来源。")
    elif facts.web_search_performed and facts.kept_web == 0:
        lines.append("用户可见说明：已完成网络检索，但没有网页通过相关性与质量门槛。")
    return "\n".join(lines)


_SEARCH_DENIAL_PATTERNS = (
    re.compile(r"我无法实际执行网络搜索[。.!！]?"),
    re.compile(r"当前没有联网检索工具[。.!！]?"),
    re.compile(r"我(?:目前)?无法联网(?:搜索|检索)?[。.!！]?"),
    re.compile(r"i cannot (?:access the internet|perform (?:a )?web search)[.!]?", re.I),
    re.compile(r"i (?:do not|don't) have (?:web|internet) access[.!]?", re.I),
)

_FALSE_COMPLETED_SEARCH_PATTERNS = (
    re.compile(r"已(?:经)?完成(?:了)?(?:网络|联网)(?:搜索|检索)[，,。.!！]?"),
    re.compile(r"(?:a )?web search was completed[,.!]?(?:\s+and)?", re.I),
)


def sanitize_search_capability_claims(
    answer: str,
    facts: EvidenceRuntimeFacts,
    *,
    language: str,
) -> str:
    """Replace only impossible search-capability denials after a real search."""
    if not facts.web_search_performed:
        replacement = (
            "本次请求未执行网络检索。"
            if language == "zh-CN"
            else "No web search was performed for this request."
        )
        sanitized = answer
        replaced = False
        for pattern in _FALSE_COMPLETED_SEARCH_PATTERNS:
            sanitized, count = pattern.subn(
                replacement if not replaced else "",
                sanitized,
            )
            replaced = replaced or count > 0
        return sanitized
    if facts.web_search_failed:
        replacement = (
            "网络检索尝试失败，本次请求未采用网络证据。"
            if language == "zh-CN"
            else "The web search attempt failed, so no web evidence was used."
        )
    elif language == "zh-CN":
        replacement = (
            "已完成网络检索，但没有网页通过相关性与质量门槛。"
            if facts.kept_web == 0
            else "已完成网络检索，并采用了符合条件的网页来源。"
        )
    else:
        replacement = (
            "A web search was completed, but no page passed the relevance and quality gates."
            if facts.kept_web == 0
            else "A web search was completed and qualified web sources were retained."
        )
    sanitized = answer
    replaced = False
    for pattern in _SEARCH_DENIAL_PATTERNS:
        sanitized, count = pattern.subn(replacement if not replaced else "", sanitized)
        replaced = replaced or count > 0
    return sanitized


def build_separated_evidence_text(
    documents: Sequence[Mapping[str, Any]],
    web: Sequence[Mapping[str, Any]],
    *,
    queries: Sequence[str],
    web_char_limit: int,
) -> str:
    """Build a single grading payload with unambiguous source-scoped IDs."""
    blocks: list[str] = []
    for index, evidence in enumerate(documents):
        blocks.append(
            f"[D{index}] (document) {document_heading(evidence)}\n"
            f"{evidence.get('content', '')}"
        )
    for index, evidence in enumerate(web):
        preview = build_web_preview(evidence, queries, char_limit=web_char_limit)
        url = evidence.get("url")
        extra = f" | URL: {url}" if url else ""
        if page := evidence.get("page"):
            extra += f" | PDF page: {page}"
        blocks.append(
            f"[W{index}] (web) {evidence.get('title', 'Untitled')}{extra}\n{preview}"
        )
    return "\n\n".join(blocks) if blocks else "No evidence available."


def _indices(ids: Sequence[str], prefix: str, size: int) -> list[int]:
    resolved: list[int] = []
    for raw in ids:
        value = str(raw).strip().upper()
        if not value.startswith(prefix):
            continue
        try:
            index = int(value[len(prefix):])
        except ValueError:
            continue
        if 0 <= index < size and index not in resolved:
            resolved.append(index)
    return resolved


def _web_rank(evidence: Mapping[str, Any]) -> tuple[float, float, int]:
    try:
        provider = float(evidence.get("provider_score") or 0.0)
    except (TypeError, ValueError):
        provider = 0.0
    try:
        score = float(evidence.get("score") or 0.0)
    except (TypeError, ValueError):
        score = 0.0
    official = int(is_qualifying_official_source(evidence))
    return provider, score, official


def _web_evidence_key(evidence: Mapping[str, Any]) -> tuple[str, str]:
    if evidence.get("page") and (span_id := evidence.get("span_id")):
        return "pdf-span", str(span_id)
    return "url", str(evidence.get("url"))


def _has_recent_publication(items: Sequence[Mapping[str, Any]]) -> bool:
    """A retrieval timestamp alone says nothing about when a source was published."""
    today = datetime.now(UTC).date()
    for item in items:
        value = item.get("published_at")
        try:
            published = date.fromisoformat(str(value)[:10])
        except ValueError:
            continue
        if 0 <= (today - published).days <= 90:
            return True
    return False


def runtime_facts_for_retained(
    documents: Sequence[Mapping[str, Any]],
    web: Sequence[Mapping[str, Any]],
    retained: Sequence[Mapping[str, Any]],
    *,
    web_search_performed: bool,
    needs_fresh_information: bool,
    official_required: bool,
    web_search_failed: bool = False,
    evidence_conflict: bool = False,
) -> EvidenceRuntimeFacts:
    kept_doc = sum(item.get("source_type") == "document" for item in retained)
    kept_web_items = [item for item in retained if item.get("source_type") == "web"]
    kept_official = sum(is_qualifying_official_source(item) for item in kept_web_items)
    return EvidenceRuntimeFacts(
        web_search_performed=web_search_performed,
        total_doc=len(documents),
        total_web=len(web),
        kept_doc=kept_doc,
        kept_web=len(kept_web_items),
        kept_official=kept_official,
        official_requirement_met=not official_required or kept_official > 0,
        freshness_covered=not needs_fresh_information or _has_recent_publication(kept_web_items),
        evidence_conflict=evidence_conflict,
        web_search_failed=web_search_failed,
    )


def refresh_runtime_facts(
    facts: EvidenceRuntimeFacts,
    retained: Sequence[Mapping[str, Any]],
    *,
    needs_fresh_information: bool,
    official_required: bool,
) -> EvidenceRuntimeFacts:
    """Recompute final kept counts after the token budget trims candidates."""
    kept_doc = sum(item.get("source_type") == "document" for item in retained)
    kept_web_items = [item for item in retained if item.get("source_type") == "web"]
    kept_official = sum(is_qualifying_official_source(item) for item in kept_web_items)
    return EvidenceRuntimeFacts(
        web_search_performed=facts.web_search_performed,
        total_doc=facts.total_doc,
        total_web=facts.total_web,
        kept_doc=kept_doc,
        kept_web=len(kept_web_items),
        kept_official=kept_official,
        official_requirement_met=not official_required or kept_official > 0,
        freshness_covered=not needs_fresh_information or _has_recent_publication(kept_web_items),
        evidence_conflict=facts.evidence_conflict,
        web_search_failed=facts.web_search_failed,
    )


def merge_separated_evidence(
    documents: Sequence[Mapping[str, Any]],
    web: Sequence[Mapping[str, Any]],
    *,
    grade: Any | None,
    queries: Sequence[str],
    needs_fresh_information: bool,
    official_required: bool,
    provider_score_threshold: float,
    web_floor: int,
    web_search_performed: bool = True,
    web_search_failed: bool = False,
    deterministic_top_n: int = 8,
) -> tuple[list[dict[str, Any]], EvidenceRuntimeFacts]:
    """Resolve separated model IDs and add only qualified deterministic floors."""
    doc_items = [dict(item) for item in documents]
    web_items = [dict(item) for item in web]
    qualifying_web = [
        item
        for item in web_items
        if is_relevant_web_evidence(
            item,
            queries,
            provider_score_threshold=provider_score_threshold,
        )
    ]
    qualifying_web.sort(key=_web_rank, reverse=True)

    if grade is None:
        # Compare per-query ranks, never raw RRF scores of unrelated searches.
        # Stable ties preserve the last successful ordering, including legacy inputs.
        selected_docs = sorted(
            doc_items, key=lambda item: item.get("rerank_rank") or item.get("rrf_rank") or 10**6
        )[:deterministic_top_n]
        selected_web = qualifying_web[: min(web_floor, len(qualifying_web))]
    else:
        selected_docs = [
            doc_items[index]
            for index in _indices(grade.relevant_document_ids, "D", len(doc_items))
        ]
        selected_web = [
            web_items[index]
            for index in _indices(grade.relevant_web_ids, "W", len(web_items))
            if is_relevant_web_evidence(
                web_items[index],
                queries,
                provider_score_threshold=provider_score_threshold,
            )
        ]

    target_web = min(max(0, web_floor), len(qualifying_web))
    selected_keys = {_web_evidence_key(item) for item in selected_web}
    for item in qualifying_web:
        if len(selected_web) >= target_web:
            break
        key = _web_evidence_key(item)
        if key not in selected_keys:
            selected_web.append(item)
            selected_keys.add(key)

    if official_required and not any(
        is_qualifying_official_source(item) for item in selected_web
    ):
        official_item = next(
            (
                item
                for item in qualifying_web
                if is_qualifying_official_source(item)
            ),
            None,
        )
        if official_item is not None and _web_evidence_key(official_item) not in selected_keys:
            selected_web.append(official_item)

    retained = selected_docs + selected_web
    facts = runtime_facts_for_retained(
        doc_items,
        web_items,
        retained,
        web_search_performed=web_search_performed,
        needs_fresh_information=needs_fresh_information,
        official_required=official_required,
        web_search_failed=web_search_failed,
        evidence_conflict=bool(
            grade is not None and getattr(grade, "evidence_conflict", False)
        ),
    )
    return retained, facts
