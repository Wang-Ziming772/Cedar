"""Scope and execute research actions against the existing retrieval services."""

from __future__ import annotations

import asyncio
import hashlib
import re
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.document_reading import blend_readings, pin_chunks, read_focus, remaining_files
from app.agent.nodes import (
    _docs_to_evidence,
    _retrieval_kwargs,
)
from app.agent.reading_cache import prepare_for_reading
from app.agent.source_intent import local_sources_only
from app.agent.state import EvidenceDict, RAGState, WebCandidate
from app.agent.web_evidence import (
    classify_source_quality,
    detect_official_requirement,
    official_domains_for_question,
    verified_first_party_urls_for_question,
)
from app.core.config import Settings
from app.core.config import settings as default_settings
from app.db.models.document import Document
from app.db.models.source import EvidenceSpan, SourceVersion
from app.retrieval.diagnostics import RetrievalUnavailableError
from app.retrieval.fusion import HybridRetriever
from app.verification.comparison import Passage, rank_passages, select_passages
from app.verification.evidence_reader import expand_evidence, find_in_source
from app.verification.sources import SourceNotFoundError, list_spans, resolve_version
from app.verification.web_source import open_web_snapshot
from app.web_search.normalizer import WebContentNormalizer
from app.web_search.service import WebSearchService

_QUERY_LIMIT = 256
_DOCUMENT_QUERY_LIMIT = 512

_DOMAIN = r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}"
_WEB_HOST_MENTION = re.compile(
    rf"https?://[^\s<>\[\](),;，。；：！？、'\"]+|(?<![a-z0-9.@_-]){_DOMAIN}(?![a-z0-9_-])",
    re.I,
)
_EXCLUSIVE = re.compile(r"\b(?:only|exclusively|sole(?:ly)?)\b|只|仅|限于|唯一", re.I)
_WEB_QUALIFIER = re.compile(
    r"\b(?:for|as|during|when)\s+(?:(?:the|a)\s+)?(?:web|online|internet|external)\b"
    r"|\b(?:web|online|internet|external)\s+(?:search|verification|citations?|sources?)"
    r"\s*(?:[:,]|\b(?:only|must)\b)"
    r"|(?:网搜|联网|网页|网上|网络|外部)(?:检索|搜索|查证|核验|验证|引用)?(?:时|仅|只|限)"
    r"|(?:用于|用来)(?:网搜|联网|网页|网上|网络|外部)",
    re.I,
)
_SOURCE_REQUEST = re.compile(
    r"\b(?:use|using|cite|citing|search|verify|check|consult|reference|trust|rely|source[s]?)\b"
    r"|使用|根据|查|搜|核验|验证|引用|来源|官方|官网|限|只看|只用",
    re.I,
)
_CLAUSE_BREAK = re.compile(
    r"[。；！？;\n]|[.?!](?=\s|$)|(?<!\S)(?:but|however)(?=[\s,])|但是|不过",
    re.I,
)
_EXCLUDED_SOURCE = re.compile(
    r"(?<!\S)(?:rather than|instead of|excluding|avoid|except|not)(?=\s)|而不是|不要|排除",
    re.I,
)
_NON_PUBLIC_SUFFIXES = frozenset(
    {
        "corp",
        "home",
        "internal",
        "invalid",
        "intranet",
        "lan",
        "local",
        "localhost",
        "onion",
        "private",
        "svc",
    }
)
_FILE_SUFFIXES = frozenset(
    {
        "csv",
        "doc",
        "docx",
        "json",
        "log",
        "md",
        "pdf",
        "ppt",
        "pptx",
        "sql",
        "tsv",
        "txt",
        "xls",
        "xlsx",
        "yaml",
        "yml",
        "zip",
    }
)
_PRIVATE_HOST_LABELS = frozenset({"intranet", "internal", "localhost", "private", "staging"})
_DOCUMENT_MENTION = re.compile(
    r"\b(?:the|this|that|uploaded|selected|local|attached)\s+(?:documents?|files?|paper)|"
    r"\b(?:attachment|knowledge base)\b|文档|文件|知识库|附件|上传|这篇论文|原文",
    re.I,
)
_PRIVATE_QUERY = re.compile(
    r"[/\\@]|%[a-f\d]{2}|"
    r"(?<![a-f\d])[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}(?![a-f\d])|"
    r"(?<![a-f\d])[a-f\d]{24,}(?![a-f\d])|"
    r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])|"
    r"\b(?:localhost|intranet|(?:internal|private|confidential|secret|tenant|user|partition|"
    r"document|chunk|session|kb)[_-](?:id|key|token|secret|url|path|code|[a-z]*\d)[\w-]*)\b|"
    r"\b(?:api[_ -]?key|password|bearer|access[_ -]?token|secret[_ -]?key)\s*[:=]|"
    r"\b(?:sk|ghp|github_pat|tvly)[_-][a-z\d_-]{12,}\b|"
    r"\b(?=[a-z\d]{24,}\b)(?=[a-z\d]*\d)[a-z\d]+\b",
    re.I,
)
_PRIVATE_EVIDENCE_VALUE = re.compile(
    r"\b(?:internal|private|confidential|secret|tenant|customer|project)[ _-]+"
    r"(?:(?:project|api)[ _-]+)?(?:id|identifier|code[ _-]?name|name|code|token|key|endpoint|host)"
    r"\s*[:=]\s*(?:[\"'`“‘]([^\n\"'`”’]+)[\"'`”’]|([\w.-]+))|"
    r"(?:内部|私有|保密|机密)(?:项目)?(?:编号|标识|代号|项目名|密钥|地址)"
    r"\s*[:：=]\s*(?:[\"'`“‘]([^\n\"'`”’]+)[\"'`”’]|([\w.-]+))",
    re.I,
)
_WORD = re.compile(r"[a-z\d]+|[\u3400-\u9fff]", re.I)
_HAN = re.compile(r"[\u3400-\u9fff]")


@dataclass(slots=True)
class ReactToolResult:
    status: Literal["ok", "empty", "rejected", "failed"]
    evidence: list[EvidenceDict] = field(default_factory=list)
    query: str | None = None
    reason: str | None = None
    candidates: list[WebCandidate] = field(default_factory=list)
    next_offset: int | None = None
    truncated: bool = False
    retrieval_report: dict | None = None


def _question(state: RAGState) -> str:
    return state.get("original_question") or state.get("standalone_question", "")


def _normalized_host(host: str) -> str:
    try:
        return host.rstrip(".").encode("idna").decode("ascii").casefold()
    except UnicodeError:
        return ""


def _public_host(host: str) -> str:
    host = _normalized_host(host)
    if not re.fullmatch(_DOMAIN, host):
        return ""
    labels = host.split(".")
    if labels[-1] in _NON_PUBLIC_SUFFIXES or _PRIVATE_HOST_LABELS.intersection(labels):
        return ""
    return host


def _url_host(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or parsed.username is not None:
            return ""
        if parsed.port == 0:
            return ""
        return _normalized_host(parsed.hostname or "")
    except ValueError:
        return ""


def _exclusive_host_clauses(question: str) -> list[tuple[frozenset[str], bool]]:
    clauses = []
    for clause in _CLAUSE_BREAK.split(question):
        source_clause = _EXCLUDED_SOURCE.split(clause, maxsplit=1)[0]
        mentions = list(_WEB_HOST_MENTION.finditer(source_clause))
        exclusive = next(
            (
                marker
                for marker in _EXCLUSIVE.finditer(source_clause)
                if not any(match.start() <= marker.start() < match.end() for match in mentions)
            ),
            None,
        )
        if exclusive is None:
            continue
        before: set[str] = set()
        after: set[str] = set()
        for match in mentions:
            raw = match.group()
            host = _url_host(raw) if "://" in raw else _normalized_host(raw)
            if not host or ("://" not in raw and host.rsplit(".", 1)[-1] in _FILE_SUFFIXES):
                continue
            nearby = source_clause[
                min(match.start(), exclusive.start()) : max(match.end(), exclusive.end())
            ]
            if len(nearby) <= 160 and (
                _SOURCE_REQUEST.search(source_clause) or len(nearby) <= len(raw) + 16
            ):
                hosts = before if match.end() <= exclusive.start() else after
                hosts.add(host)
        hosts = after or before
        if hosts:
            clauses.append((frozenset(hosts), bool(_WEB_QUALIFIER.search(source_clause))))
    return clauses


def required_web_hosts(question: str) -> frozenset[str]:
    """Resolve homepage domain constraints stated in the user's request."""
    return frozenset(
        host for hosts, _web_only in _exclusive_host_clauses(question) for host in hosts
    )


def web_url_matches_hosts(url: str, hosts: Collection[str]) -> bool:
    """Match an exact host or a subdomain on a DNS label boundary."""
    host = _public_host(_url_host(url))
    return bool(host) and any(host == allowed or host.endswith(f".{allowed}") for allowed in hosts)


def _candidate(url: str, title: str = "", snippet: str = "", query: str = "",
               provider_date: str | None = None, *,
               required_domains: Collection[str] = ()) -> WebCandidate:
    return {
        "candidate_id": "url:" + hashlib.sha256(url.encode()).hexdigest()[:24],
        "url": url, "title": title[:180], "snippet": snippet[:900],
        "query": query, "provider_date": provider_date,
        "required_domains": sorted(required_domains),
    }


def user_web_candidates(state: RAGState) -> list[WebCandidate]:
    hosts = required_web_hosts(_question(state))
    urls = dict.fromkeys(
        match.group().rstrip(".!?")
        for match in _WEB_HOST_MENTION.finditer(state.get("original_question", ""))
        if match.group().lower().startswith(("https://", "http://"))
    )
    return [
        _candidate(url) for url in urls
        if len(url) <= 2048 and _public_host(_url_host(url))
        and (not hosts or web_url_matches_hosts(url, hosts))
    ][:5]


def _source_evidence(
    spans: list[EvidenceSpan], version: SourceVersion, state: RAGState, query: str = ""
) -> list[EvidenceDict]:
    url = version.final_url
    question = _question(state)
    quality = classify_source_quality(
        url or "",
        official_domains=required_web_hosts(question) or official_domains_for_question(question),
        verified_first_party_urls=verified_first_party_urls_for_question(question),
    )
    published = version.published_at
    return [
        EvidenceDict(
            source_type="web" if version.kind == "web" else "document",
            document_id=version.document_id,
            title=version.original_name,
            content=span.text,
            section=span.section,
            page=span.locator.get("page"),
            span_id=span.id,
            evidence_id=f"span:{span.id}",
            source_version_id=version.id,
            parse_build_id=span.parse_build_id,
            reading_coverage=version.coverage or {},
            url=url,
            published_at=datetime.combine(published, time.min, UTC).isoformat()
            if published else None,
            accessed_at=version.acquired_at.isoformat(),
            effective_at=version.effective_at.isoformat() if version.effective_at else None,
            source_quality=quality,
            is_official=quality in {"official", "first_party_platform"},
            query_matches=[query] if query else [],
        )
        for span in spans
    ]


def document_citations_allowed(state: RAGState) -> bool:
    """An exclusive website citation rule can still leave documents usable as leads."""
    question = _question(state)
    if any(not web_only for _hosts, web_only in _exclusive_host_clauses(question)):
        return False
    return not any(
        detect_official_requirement(clause) and not _WEB_QUALIFIER.search(clause)
        for clause in _CLAUSE_BREAK.split(question)
    )


def documents_allowed(state: RAGState) -> bool:
    if state.get("failure_reason") or state.get("source_lock") == "ambiguous":
        return False
    if not state.get("partition_id") or not state.get("knowledge_base_ids"):
        return False
    if state.get("source_lock") == "named_document":
        return bool(state.get("target_document_ids"))
    if state.get("web_search_required") and not state.get("requires_document_retrieval", True):
        return False
    return document_citations_allowed(state) or bool(_DOCUMENT_MENTION.search(_question(state)))


def web_allowed(state: RAGState, config: Settings = default_settings) -> bool:
    if (
        not config.web_search_enabled
        or not state.get("partition_id")
        or state.get("failure_reason")
        or state.get("source_lock") == "ambiguous"
        or state.get("retrieval_mode") not in {"hybrid", "fallback"}
        or local_sources_only(_question(state))
    ):
        return False
    hosts = required_web_hosts(_question(state))
    if hosts and not any(_public_host(host) for host in hosts):
        return False
    return (
        state.get("retrieval_mode") == "hybrid"
        or state.get("source_lock") != "named_document"
        or bool(state.get("allow_supplement"))
    )


def _normalized_query(query: str, limit: int) -> str:
    if not isinstance(query, str):
        return ""
    normalized = unicodedata.normalize("NFKC", query)
    if any(unicodedata.category(char) in {"Cc", "Cf"} for char in normalized):
        return ""
    normalized = " ".join(normalized.split())
    return normalized if 0 < len(normalized) <= limit else ""


def _contains_phrase(text: str, phrase: str) -> bool:
    phrase = " ".join(unicodedata.normalize("NFKC", phrase).casefold().split())
    if not phrase:
        return False
    if _HAN.search(phrase):
        return phrase in text
    return re.search(rf"(?<![a-z\d]){re.escape(phrase)}(?![a-z\d])", text) is not None


def _protected_phrases(state: RAGState) -> set[str]:
    values = {
        str(value)
        for value in (
            state.get("partition_id"),
            state.get("user_id"),
            state.get("conversation_id"),
            state.get("run_id"),
            *state.get("knowledge_base_ids", []),
            *state.get("target_document_ids", []),
            *state.get("protected_aliases", []),
        )
        if value
    }
    for document in state.get("available_documents", []):
        values.add(document["document_id"])
    names = {
        *state.get("available_document_names", []),
        *state.get("target_document_names", []),
        *(document["original_name"] for document in state.get("available_documents", [])),
    }
    for name in names:
        filename = name.replace("\\", "/").rsplit("/", 1)[-1]
        values.update((filename, filename.rsplit(".", 1)[0]))
    for item in state.get("document_evidence", []):
        values.update(value for value in (item.get("chunk_id"), item.get("evidence_id")) if value)
        for match in _PRIVATE_EVIDENCE_VALUE.finditer(str(item.get("content") or "")):
            values.update(value.strip(" .'") for value in match.groups() if value)
    return values


def _copies_document_passage(query: str, documents: list[EvidenceDict]) -> bool:
    words = _WORD.findall(query)
    passages = set()
    for index, word in enumerate(words):
        size = 14 if _HAN.fullmatch(word) else 6
        if index + size <= len(words):
            passages.add(" ".join(words[index : index + size]))
    if not passages:
        return False
    for item in documents:
        content = unicodedata.normalize("NFKC", str(item.get("content") or "")).casefold()
        content_words = f" {' '.join(_WORD.findall(content))} "
        if any(f" {passage} " in content_words for passage in passages):
            return True
    return False


def _public_query(query: str, state: RAGState) -> str:
    query = _normalized_query(query, _QUERY_LIMIT)
    folded = query.casefold()
    if not _WORD.search(folded) or _PRIVATE_QUERY.search(folded):
        return ""
    if _PRIVATE_EVIDENCE_VALUE.search(folded):
        return ""
    for match in _WEB_HOST_MENTION.finditer(folded):
        raw = match.group()
        if _public_host(raw) == "" or raw.rsplit(".", 1)[-1] in _FILE_SUFFIXES:
            return ""
    for site in re.findall(r"\bsite:([^\s]+)", folded):
        if not _public_host(site):
            return ""
    if any(_contains_phrase(folded, value) for value in _protected_phrases(state)):
        return ""
    if _copies_document_passage(folded, state.get("document_evidence", [])):
        return ""
    return query


class ReactTools:
    def __init__(
        self,
        hybrid_retriever: HybridRetriever,
        web_search_service: WebSearchService,
        db_session_factory: async_sessionmaker[AsyncSession],
        settings: Settings | None = None,
    ) -> None:
        self._retriever = hybrid_retriever
        self._web_search = web_search_service
        self._db_session_factory = db_session_factory
        self._settings = settings if settings is not None else default_settings
        self._normalizer = WebContentNormalizer()

    def documents_allowed(self, state: RAGState) -> bool:
        return documents_allowed(state)

    def web_allowed(self, state: RAGState) -> bool:
        return web_allowed(state, self._settings)

    async def _ready_ids(self, state: RAGState, candidates: Collection[str]) -> set[str]:
        ids = set(candidates)
        if state.get("source_lock") == "named_document":
            ids.intersection_update(state.get("target_document_ids", []))
        if "available_documents" in state:
            ids.intersection_update(
                document["document_id"] for document in state["available_documents"]
            )
        if not ids:
            return ids

        async with self._db_session_factory() as db:
            rows = await db.scalars(
                select(Document.id).where(
                    Document.id.in_(ids),
                    Document.partition_id == state["partition_id"],
                    Document.knowledge_base_id.in_(state["knowledge_base_ids"]),
                    Document.status == "ready",
                )
            )
        return set(rows.all())

    async def _scoped_evidence(
        self,
        state: RAGState,
        documents: list[Any],
        document_ids: list[str] | None,
    ) -> list[EvidenceDict]:
        allowed_ids = set(document_ids or [])
        kb_ids = set(state["knowledge_base_ids"])
        candidates = []
        for doc in documents:
            metadata = getattr(doc, "metadata", {}) or {}
            document_id = str(metadata.get("document_id") or "")
            if not document_id or (allowed_ids and document_id not in allowed_ids):
                continue
            if metadata.get("partition_id", state["partition_id"]) != state["partition_id"]:
                continue
            if metadata.get("knowledge_base_id") and metadata["knowledge_base_id"] not in kb_ids:
                continue
            candidates.append(doc)

        evidence = _docs_to_evidence(candidates)
        ready = await self._ready_ids(state, {str(item.get("document_id")) for item in evidence})
        seen: set[str] = set()
        results: list[EvidenceDict] = []
        for item in evidence:
            evidence_id = item.get("evidence_id")
            if (
                item.get("document_id") in ready
                and evidence_id
                and evidence_id not in seen
                and str(item.get("content") or "").strip()
            ):
                seen.add(evidence_id)
                results.append(item)
        if state.get("user_id") and any(item.get("content_sha256") for item in results):
            if not document_ids and not state.get("document_queries"):
                await prepare_for_reading(
                    self._db_session_factory, state,
                    (e.get("document_id") for e in results[:8] if e.get("content_sha256")),
                )
            async with self._db_session_factory() as db:
                await pin_chunks(db, state, results[:12])
        return results

    async def search_documents(
        self, state: RAGState, query: str, document_id: str | None = None
    ) -> ReactToolResult:
        query = _normalized_query(query, _DOCUMENT_QUERY_LIMIT)
        if not self.documents_allowed(state) or not query:
            return ReactToolResult("rejected", reason="document_scope_or_query")

        document_ids = None
        executed_query = None
        try:
            focus = (
                [document_id] if document_id is not None else state.get("target_document_ids", [])
            )
            if document_id is not None or state.get("source_lock") == "named_document":
                document_ids = sorted(await self._ready_ids(state, focus))
                if not document_ids:
                    return ReactToolResult("rejected", reason="document_outside_scope")
            executed_query = query
            focused: list[EvidenceDict] = []
            if document_ids and not state.get("document_queries"):
                await prepare_for_reading(self._db_session_factory, state, document_ids)
                async with self._db_session_factory() as db:
                    focused = await read_focus(db, {**state, "target_document_ids": document_ids})
                document_ids = remaining_files(document_ids, focused)
                if focused and not document_ids:
                    return ReactToolResult("ok", blend_readings(focused, []), query=query)
            documents = await self._retriever.retrieve(
                queries=[query],
                partition_id=state["partition_id"],
                knowledge_base_ids=state["knowledge_base_ids"],
                document_ids=document_ids,
                **_retrieval_kwargs(
                    state.get("intent", "knowledge_query"),
                    state.get("retrieval_scope", "focused"),
                    state.get("answer_detail", "standard"),
                ),
            )
            retrieved = await self._scoped_evidence(state, documents, document_ids)
            evidence = blend_readings(focused, retrieved)
        except RetrievalUnavailableError:
            raise
        except Exception:
            return ReactToolResult("failed", query=executed_query, reason="document_search_failed")
        report = getattr(documents, "report", None)
        return ReactToolResult(
            "ok" if evidence else "empty", evidence, query=query, retrieval_report=report,
            reason="document_unreadable" if report and report["status"] == "unreadable" else None,
        )

    async def revalidate_prior_documents(self, state: RAGState) -> list[EvidenceDict]:
        if not self.documents_allowed(state):
            return []
        exact = getattr(self._retriever, "retrieve_exact_chunks", None)
        if not callable(exact):
            return []
        prior = {
            (str(item["document_id"]), str(item["chunk_id"]))
            for item in state.get("prior_document_evidence", [])
            if item.get("document_id") and item.get("chunk_id")
        }
        try:
            ready = await self._ready_ids(state, {document_id for document_id, _chunk in prior})
            if not ready:
                return []
            chunk_ids = sorted(
                {chunk_id for document_id, chunk_id in prior if document_id in ready}
            )
            document_ids = sorted(ready)
            documents = await exact(
                chunk_ids=chunk_ids,
                partition_id=state["partition_id"],
                knowledge_base_ids=state["knowledge_base_ids"],
                document_ids=document_ids,
            )
            evidence = await self._scoped_evidence(state, documents, document_ids)
        except Exception:
            return []
        return [
            {**item, "is_prior_snapshot": True}
            for item in evidence
            if (str(item.get("document_id")), str(item.get("chunk_id"))) in prior
        ]

    async def expand_document(
        self, state: RAGState, evidence_id: str, *, scope: str = "adjacent"
    ) -> ReactToolResult:
        if scope not in ("adjacent", "page", "section"):
            return ReactToolResult("rejected", reason="invalid_context_scope")
        web_pdf = next((
            item for item in state.get("web_evidence", [])
            if item.get("evidence_id") == evidence_id and item.get("page") and item.get("span_id")
        ), None)
        if web_pdf:
            if not self.web_allowed(state) or not state.get("user_id"):
                return ReactToolResult("rejected", reason="web_scope")
            from app.verification.policy import check_legacy_outbound

            await check_legacy_outbound("web")
            async with self._db_session_factory() as db:
                try:
                    result = await expand_evidence(
                        db, state["partition_id"], web_pdf["span_id"], user_id=state["user_id"],
                        knowledge_base_ids=(),
                        scope=cast(Literal["adjacent", "page", "section"], scope),
                    )
                except SourceNotFoundError:
                    return ReactToolResult("rejected", reason="source_outside_scope")
                query = next(iter(web_pdf.get("query_matches", [])), "")
                evidence = _source_evidence(result.spans, result.version, state, query)
                return ReactToolResult(
                    "ok" if evidence else "empty", evidence, truncated=result.truncated,
                )
        if not self.documents_allowed(state):
            return ReactToolResult("rejected", reason="document_scope")
        anchor = next(
            (
                item
                for item in state.get("document_evidence", [])
                if item.get("evidence_id") == evidence_id and item.get("source_type") == "document"
            ),
            None,
        )
        if not anchor or not anchor.get("document_id"):
            return ReactToolResult("rejected", reason="unknown_document_evidence")
        document_id = str(anchor["document_id"])
        if not await self._ready_ids(state, [document_id]):
            return ReactToolResult("rejected", reason="document_outside_scope")
        if span_id := anchor.get("span_id"):
            async with self._db_session_factory() as db:
                try:
                    result = await expand_evidence(
                        db, state["partition_id"], span_id, user_id=state["user_id"],
                        knowledge_base_ids=state["knowledge_base_ids"],
                        document_ids=[document_id],
                        scope=cast(Literal["adjacent", "page", "section"], scope),
                    )
                except SourceNotFoundError:
                    return ReactToolResult("rejected", reason="source_outside_scope")
                evidence = _source_evidence(result.spans, result.version, state)
                return ReactToolResult(
                    "ok" if evidence else "empty", evidence, truncated=result.truncated,
                )
        if scope != "adjacent":
            return ReactToolResult("empty", reason="source_has_no_frozen_locator")
        index = anchor.get("chunk_index")
        if type(index) is not int or index < 0:
            return ReactToolResult("empty", reason="no_chunk_position")
        try:
            documents = await self._retriever.retrieve_structure_chunks(
                anchors=[dict(anchor)],
                partition_id=state["partition_id"],
                knowledge_base_ids=state["knowledge_base_ids"],
                document_ids=[document_id],
            )
            evidence = await self._scoped_evidence(state, documents, [document_id])
        except Exception:
            return ReactToolResult("failed", reason="document_expansion_failed")
        neighbors = [
            item
            for item in evidence
            if item.get("chunk_index") in {index - 1, index + 1}
            and item.get("evidence_id") != evidence_id
        ]
        return ReactToolResult("ok" if neighbors else "empty", neighbors)

    async def find_in_source(
        self, state: RAGState, source_version_id: str, query: str, *,
        page: int | None = None, section: str | None = None, offset: int = 0,
        view: str = "literal",
    ) -> ReactToolResult:
        query = query.strip()
        if (
            not query or len(query) > _DOCUMENT_QUERY_LIMIT
            or view not in {"literal", "table", "section", "outline"}
        ):
            return ReactToolResult("rejected", reason="invalid_literal_query")
        document_anchor = next((
            item for item in state.get("document_evidence", [])
            if item.get("source_version_id") == source_version_id
        ), None)
        web_anchor = next((
            item for item in state.get("web_evidence", [])
            if item.get("source_version_id") == source_version_id
        ), None)
        anchor = document_anchor or web_anchor
        if web_anchor:
            if not self.web_allowed(state):
                return ReactToolResult("rejected", reason="web_scope")
            from app.verification.policy import check_legacy_outbound

            await check_legacy_outbound("web")
            document_ids = None
        else:
            document_id = (
                document_anchor.get("document_id") if document_anchor else source_version_id
            )
            if not document_id or not self.documents_allowed(state):
                return ReactToolResult("rejected", reason="document_scope")
            document_ids = await self._ready_ids(state, [document_id])
            if not document_ids:
                return ReactToolResult("rejected", reason="source_outside_scope")
        if not state.get("user_id"):
            return ReactToolResult("rejected", reason="source_outside_scope")
        async with self._db_session_factory() as db:
            try:
                result = await find_in_source(
                    db, state["partition_id"], source_version_id, query,
                    user_id=state["user_id"],
                    knowledge_base_ids=state.get("knowledge_base_ids", []),
                    document_ids=document_ids,
                    build_id=anchor.get("parse_build_id") if anchor else None,
                    page=page, section=section, offset=offset, view=view,
                )
            except SourceNotFoundError:
                return ReactToolResult("rejected", reason="source_outside_scope")
            # For web, only a snapshot from this run can reach this branch.
            matches = web_anchor.get("query_matches", []) if web_anchor else []
            original_query = matches[0] if matches else ""
            evidence = _source_evidence(result.spans, result.version, state, original_query)
            return ReactToolResult(
                "ok" if evidence else "empty", evidence, query=query,
                next_offset=result.next_offset, truncated=result.truncated,
            )

    async def search_web(
        self, state: RAGState, query: str, *, max_results: int, timeout: float | None = None,
        domain: str | None = None, start_date: date | None = None, end_date: date | None = None,
    ) -> ReactToolResult:
        if (
            not self.web_allowed(state) or max_results <= 0
            or (timeout is not None and timeout <= 0)
        ):
            return ReactToolResult("rejected", reason="web_scope_or_budget")
        query = _public_query(query, state)
        if not query:
            return ReactToolResult("rejected", reason="web_query_not_public")

        requested_hosts = required_web_hosts(_question(state))
        hosts = frozenset(host for host in requested_hosts if _public_query(host, state))
        if not hosts and requested_hosts:
            return ReactToolResult("rejected", reason="web_domain_outside_scope")
        if domain:
            domain = _public_host(domain)
            if (
                not domain or not _public_query(domain, state)
                or (hosts and not web_url_matches_hosts(f"https://{domain}", hosts))
            ):
                return ReactToolResult("rejected", reason="web_domain_outside_scope")
            hosts = frozenset({domain})

        try:
            async with asyncio.timeout(timeout):
                results = await self._web_search.discover(
                    partition_id=state["partition_id"], query=query,
                    allowed_domains=tuple(sorted(hosts)), start_date=start_date, end_date=end_date,
                    max_results=min(max_results, self._settings.web_search_max_results_per_query),
                )
        except TimeoutError:
            return ReactToolResult("failed", query=query, reason="web_search_timeout")
        except Exception:
            return ReactToolResult("failed", query=query, reason="web_search_failed")

        found: dict[str, WebCandidate] = {}
        for result in results[:max_results]:
            url = str(result.url)
            if (
                len(url) > 2048 or not _public_host(_url_host(url))
                or (hosts and not web_url_matches_hosts(url, hosts))
            ):
                continue
            candidate = _candidate(
                url, result.title, result.snippet, query,
                result.published_at.date().isoformat() if result.published_at else None,
                required_domains=hosts,
            )
            key = self._normalizer.canonicalize_url(url)
            found.setdefault(key, candidate)
        return ReactToolResult(
            "ok" if found else "empty", query=query, candidates=list(found.values()),
        )

    async def open_web_source(self, state: RAGState, candidate_id: str) -> ReactToolResult:
        from app.verification.policy import check_legacy_outbound

        if not self.web_allowed(state) or not state.get("user_id"):
            return ReactToolResult("rejected", reason="web_scope")
        candidates = {item["candidate_id"]: item for item in user_web_candidates(state)}
        candidates.update(state.get("react_web_candidates", {}))
        candidate = candidates.get(candidate_id)
        if not candidate:
            return ReactToolResult("rejected", reason="unknown_web_candidate")

        hosts = required_web_hosts(_question(state))
        discovery_hosts = candidate["required_domains"]

        async def authorize_url(url: str) -> None:
            if not _public_host(_url_host(url)) or (
                hosts and not web_url_matches_hosts(url, hosts)
            ) or (
                discovery_hosts and not web_url_matches_hosts(url, discovery_hosts)
            ):
                raise SourceNotFoundError()
            await check_legacy_outbound("web")

        try:
            snapshot = await open_web_snapshot(
                self._db_session_factory, state["partition_id"], state["user_id"],
                candidate["url"], authorize_url=authorize_url,
            )
        except SourceNotFoundError:
            return ReactToolResult("rejected", reason="web_domain_outside_scope")
        if snapshot is None:
            return ReactToolResult("empty", reason="web_original_unavailable")

        query = candidate["query"] or _question(state)
        async with self._db_session_factory() as db:
            version = await resolve_version(
                db, state["partition_id"], snapshot.source_version_id, user_id=state["user_id"],
            )
            if version.final_url != snapshot.url:
                return ReactToolResult("empty", reason="web_snapshot_redirect_changed")
            is_pdf = version.mime_type == "application/pdf"
            spans = await list_spans(
                db, state["partition_id"], version.id, build_id=snapshot.build_id,
                user_id=state["user_id"], limit=None if is_pdf else 200,
            )
            passages = [
                Passage(span.id, "web", version.id, span.text, span.section or "",
                        span.ordinal, span.locator)
                for span in spans
            ]
            by_id = {span.id: span for span in spans}
            focus = _question(state)[:768]
            if is_pdf:
                for title in (snapshot.title, candidate["title"]):
                    if title:
                        focus = re.sub(re.escape(title), "", focus, flags=re.IGNORECASE)
            relevant = (
                rank_passages(passages, focus or query)[:5]
                if is_pdf else select_passages(passages, query, limit=5)
            )
            picked = [by_id[item.id] for item in relevant or passages[:5]]
            evidence = _source_evidence(picked, version, state, query)
            related = []
            if pdf_url := snapshot.related_pdf:
                related.append(_candidate(
                    pdf_url, snapshot.title, "Full paper PDF advertised by this page.", query,
                    required_domains=discovery_hosts,
                ))
            return ReactToolResult(
                "ok" if evidence or related else "empty", evidence, query=query,
                candidates=related,
                truncated=(version.status == "partial" if is_pdf else len(spans) == 200),
                reason="pdf_text_unavailable" if is_pdf and not spans else None,
            )
