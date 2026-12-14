"""Live, opt-in public-only question. The isolated workspace has zero local files.

One Tavily discovery and at most two opened pages per run. The link case gives a
known URL instead of requiring discovery. Nothing in this module mocks a page,
rewrites an agent response or supplies a correct answer to the model.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from sqlalchemy import select
from starlette.requests import Request

from app.agent.graph import build_graph
from app.agent.react_tools import required_web_hosts
from app.agent.service import AgentService
from app.api.deps import PartitionScope
from app.core.config import settings
from app.db.base import Base
from app.db.models import Conversation, KnowledgeBase, Message, Partition, PartitionMember, User
from app.db.session import async_session, engine
from app.verification.policy import PartitionEgressPolicy, legacy_egress
from app.verification.sources import get_span, resolve_version
from app.web_search.service import WebSearchService
from evals.papers.answers import EFFORT, Observe
from evals.papers.corpus import LIBRARY, clean, sha
from evals.papers.demo import PARTITION, USER
from evals.papers.retrieval import benchmark_dir

TITLE = LIBRARY["lost"]["title"]
QUERY = (
    "请核对合成 key-value retrieval 实验选了哪三种键值对数量，"
    "每种设置测了多少个样本？请附 PDF 物理页码和原文引用。"
)
QUESTIONS = {
    "search": f"联网搜索时只用 arxiv.org 原文，查找 {TITLE}（2307.03172）并打开 PDF。{QUERY}",
    "link": f"仅用 https://arxiv.org/pdf/2307.03172v3 这篇论文。{QUERY}",
}


class NoLocal:
    calls = 0

    async def retrieve(self, *args, **kwargs):
        self.calls += 1
        raise AssertionError("An empty workspace must not invoke the local retriever")


class BoundedDiscovery(WebSearchService):
    calls = 0
    results = 0

    async def discover(self, *args, **kwargs):
        self.calls += 1
        if self.calls > 1 or set(kwargs.get("allowed_domains") or ()) != {"arxiv.org"}:
            raise AssertionError("Public benchmark search left its original scope")
        results = await super().discover(*args, **kwargs)
        self.results += len(results)
        return results


async def empty_workspace(key: str) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_session() as db:
        db.add(User(id=USER, username=USER, display_name="Public Demo", password_hash="disabled"))
        await db.flush()
        db.add(Partition(id=PARTITION, name="公开论文", slug=PARTITION, created_by=USER))
        await db.flush()
        db.add(PartitionMember(user_id=USER, partition_id=PARTITION, role="owner"))
        db.add(
            PartitionEgressPolicy(
                partition_id=PARTITION,
                policy={
                    "allow_cloud": True,
                    "allow_web": True,
                    "allowed_domains": [],
                    "allowed_knowledge_base_ids": None,
                },
            )
        )
        db.add(
            Conversation(
                id=key,
                partition_id=PARTITION,
                created_by=USER,
                title=key,
                retrieval_mode="hybrid",
            )
        )
        await db.commit()


async def proof(db, ref: dict) -> dict:
    url = ref["url"]
    if ref.get("source_type") != "web" or urlsplit(url).hostname != "arxiv.org":
        raise ValueError("Citation is not from the permitted domain")
    span = await get_span(db, PARTITION, ref["span_id"], user_id=USER)
    version = await resolve_version(db, PARTITION, span.source_version_id, user_id=USER)
    if (
        version.kind != "web"
        or version.final_url != url
        or span.source_version_id != ref.get("source_version_id")
        or span.parse_build_id != ref.get("parse_build_id")
        or span.locator.get("page") != ref.get("page")
        or sha(span.text.encode()) != span.sha256
    ):
        raise ValueError("Saved citation is not on the advertised source version and page")
    quote = clean(ref.get("quote") or "")
    return {
        "key": ref["source_id"],
        "page": ref.get("page"),
        "url": url,
        "mime": version.mime_type,
        "sha256": version.sha256,
        "same_pdf": version.sha256 == LIBRARY["lost"]["sha256"],
        "exact": bool(quote) and quote in clean(span.text),
    }


async def run(case: str) -> None:
    folder = benchmark_dir()
    question = QUESTIONS[case]
    if (
        required_web_hosts(question) != {"arxiv.org"}
        or settings.deepseek_api_key.get_secret_value() in {"offline", ""}
        or settings.tavily_api_key.get_secret_value() in {"offline", ""}
        or urlsplit(settings.deepseek_base_url).hostname != "api.deepseek.com"
        or not settings.deepseek_base_url.startswith("https://")
        or settings.ollama_intent_router_enabled
        or settings.reranker_provider != "none"
        or not settings.web_search_enabled
        or settings.web_search_max_retries != 0
        or settings.web_search_max_queries != 1
        or settings.web_search_max_pages != 2
    ):
        raise RuntimeError("Use the public CPU guard with official endpoints and hard limits")
    key = f"empty-{case}"
    await empty_workspace(key)
    local = NoLocal()
    web = BoundedDiscovery()
    observe = Observe(
        build_graph(
            db_session_factory=async_session,
            hybrid_retriever=local,
            web_search_service=web,
        )
    )
    service = AgentService(observe, async_session)
    request = Request({"type": "http", "headers": [], "path_params": {"conversation_id": key}})
    scope = PartitionScope(USER, PARTITION, "owner")
    start = time.perf_counter()
    async with async_session() as db, asynccontextmanager(legacy_egress)(request, scope, db):
        result = await service.run(
            user_id=USER,
            partition_id=PARTITION,
            conversation_id=key,
            user_message=question,
            client_request_id=f"{key}-once",
            knowledge_base_ids=[],
            retrieval_mode="hybrid",
            reasoning_effort=EFFORT,
        )
    state = observe.state
    async with async_session() as db:
        assert not await db.scalar(select(KnowledgeBase.id))
        saved = (
            await db.scalars(
                select(Message).where(Message.conversation_id == key, Message.role == "assistant")
            )
        ).one()
        assert saved.content == result["answer"] and saved.content.strip()
        refs = saved.citations_json or []
        assert [c["source_id"] for c in refs] == [c["source_id"] for c in result["citations"]]
        quotes = [await proof(db, ref) for ref in refs]
    row = {
        "case": case,
        "model": settings.deepseek_model,
        "effort": EFFORT,
        "question": question,
        "seconds": round(time.perf_counter() - start, 3),
        "reply": result["answer"],
        "quotes": quotes,
        "nodes": [s["node"] for s in result["trace"]],
        "search_calls": web.calls,
        "search_results": web.results,
        "pages_attempted": state.get("react_web_pages", 0),
        "evidence_pages": sorted(
            {item["page"] for item in state.get("web_evidence", []) if item.get("page")}
        ),
        "local_retrievals": local.calls,
        "loaded_torch": "torch" in sys.modules,
        "embedding_provider": settings.embedding_provider,
        "reranker_provider": settings.reranker_provider,
    }
    (folder / "public.json").write_text(
        json.dumps(row, ensure_ascii=False, indent=2), encoding="utf8"
    )
    print({k: v for k, v in row.items() if k not in {"reply", "question"}})
    if (
        local.calls
        or row["embedding_provider"] != "none"
        or row["reranker_provider"] != "none"
        or state.get("document_evidence")
        or web.calls > 1
        or row["pages_attempted"] > 2
        or any(not q["exact"] for q in quotes)
    ):
        raise AssertionError("Unexpected scope or unanchored citation")
    if not quotes or (case == "search" and not web.results):
        raise AssertionError("Original page could not be cited, inspect public.json")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--case", choices=QUESTIONS, required=True)
    args = parser.parse_args()
    try:
        await run(args.case)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
