"""User-initiated regeneration from a sealed list of local evidence identities.

Never store the generated text, query, excerpts or model thoughts in the receipt.
Check the last user turn at admission, then resolve every pointer from the live
authorized stores after validate_scope and before issuing a model request.
"""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.document_reading import pin_chunks, span_item
from app.agent.evidence_path import grade_keys
from app.agent.evidence_snapshot import document_evidence_id
from app.agent.file_scope import same_scope
from app.agent.state import EvidenceDict, RAGState
from app.agent.web_evidence import EvidenceRuntimeFacts
from app.core.errors import RunNotRetryableError
from app.db.models import AgentRun, Document, Message
from app.db.models.source import EvidenceSpan
from app.verification.evidence_reader import _authorized_version
from app.verification.sources import SourceNotFoundError, digest, resolve_build

KEY = "retry_evidence"
_MAX_ITEMS = 32


def _unavailable() -> RunNotRetryableError:
    return RunNotRetryableError("已保存的证据或问题范围发生变化，请重新检索。")


def has_receipt(run: AgentRun) -> bool:
    return bool(
        run.status in ("failed", "cancelled")
        and not run.assistant_message_id
        and (run.trace_json or {}).get(KEY, {}).get("items")
    )


async def admit_retry(
    db: AsyncSession,
    *,
    source_id: str,
    partition_id: str,
    user_id: str,
    conversation_id: str,
    content: str,
    knowledge_base_ids: list[str],
    selected: list[str],
    mode: str,
) -> str:
    """Called with the conversation lock held. Reuse the question, never append a copy."""
    source = await db.scalar(
        select(AgentRun)
        .where(
            AgentRun.conversation_id == conversation_id,
            AgentRun.partition_id == partition_id,
            AgentRun.requested_by == user_id,
        )
        .order_by(AgentRun.created_at.desc(), AgentRun.id.desc())
        .limit(1)
    )
    if (
        not source
        or source.id != source_id
        or not has_receipt(source)
        or source.retrieval_mode != mode
        or set(source.knowledge_base_ids_json) != set(knowledge_base_ids)
        or not same_scope(source.trace_json, selected)
    ):
        raise _unavailable()
    message = await db.scalar(
        select(Message)
        .where(
            Message.conversation_id == conversation_id,
            Message.partition_id == partition_id,
        )
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(1)
    )
    if (
        not message
        or message.id != source.user_message_id
        or message.role != "user"
        or message.author_user_id != user_id
        or message.content != content
        or not same_scope(message.trace_json, selected)
        or digest(content) != source.trace_json[KEY].get("question_hash")
    ):
        raise _unavailable()
    return message.id


async def record_inputs(db_factory, state: RAGState, fitted: list[EvidenceDict]) -> None:
    """Save only replayable local inputs. Web or incomplete inputs require fresh retrieval."""
    if db_factory is None or not state.get("run_id") or not state.get("user_id"):
        return
    # Adjacent chunks may have been fetched after initial retrieval. Pin them
    # before recording a hash or building citations, including in mixed answers.
    pending = [
        item
        for item in fitted
        if item.get("source_type") == "document"
        and item.get("chunk_id")
        and item.get("content_sha256")
        and not item.get("parse_build_id")
        and not item.get("is_prior_snapshot")
    ]
    if pending:
        async with db_factory() as db:
            await pin_chunks(db, state, pending)
    if not 1 <= len(fitted) <= _MAX_ITEMS or any(
        item.get("source_type") != "document"
        or not item.get("document_id")
        or not (item.get("span_id") or item.get("chunk_id"))
        or not item.get("content")
        or item.get("is_prior_snapshot")
        for item in fitted
    ):
        return
    ids = {item["document_id"] for item in fitted}
    async with db_factory() as db:
        run = await db.get(AgentRun, state["run_id"])
        if (
            not run
            or run.status != "running"
            or run.partition_id != state["partition_id"]
            or run.conversation_id != state["conversation_id"]
            or run.requested_by != state["user_id"]
        ):
            raise _unavailable()
        files = dict(
            (
                await db.execute(
                    select(Document.id, Document.sha256).where(
                        Document.id.in_(ids),
                        Document.partition_id == state["partition_id"],
                        Document.knowledge_base_id.in_(state["knowledge_base_ids"]),
                        Document.status == "ready",
                    )
                )
            ).all()
        )
        if ids != set(files):
            raise _unavailable()
        entries = []
        for item in fitted:
            sha = digest(item["content"])
            if item.get("chunk_id") and item.get("content_sha256") != sha:
                return
            if not item.get("chunk_id") and not item.get("parse_build_id"):
                return
            entries.append(
                {
                    "document": item["document_id"],
                    "file_hash": files[item["document_id"]],
                    "chunk": item.get("chunk_id"),
                    "span": item.get("span_id"),
                    "version": item.get("source_version_id"),
                    "build": item.get("parse_build_id"),
                    "page": item.get("page"),
                    "hash": sha,
                }
            )
        receipt = {
            "items": entries,
            "question_hash": digest(state["original_question"]),
            "targets": state.get("target_document_ids") or [],
            "intent": state.get("intent", "knowledge_query"),
            "scope": state.get("retrieval_scope", "focused"),
            "detail": state.get("answer_detail", "standard"),
            "partial": bool(state.get("document_partial")),
        }
        saved = await db.execute(
            update(AgentRun)
            .where(
                AgentRun.id == run.id,
                AgentRun.status == "running",
            )
            .values(trace_json={**(run.trace_json or {}), KEY: receipt})
        )
        if saved.rowcount != 1:
            raise _unavailable()
        await db.commit()


async def _live_items(
    db: AsyncSession,
    state: RAGState,
    retriever: Any,
    receipt: dict,
) -> list[EvidenceDict]:
    refs = receipt.get("items", [])
    if not 1 <= len(refs) <= _MAX_ITEMS or receipt.get("question_hash") != digest(
        state["original_question"]
    ):
        raise _unavailable()
    doc_ids = {r["document"] for r in refs}
    targets = set(state.get("target_document_ids") or [])
    scope = set(state.get("selected_document_ids") or [])
    if (
        (scope and not doc_ids <= scope)
        or (targets and not doc_ids <= targets)
        or targets != set(receipt.get("targets") or [])
        or state.get("source_lock") == "ambiguous"
    ):
        raise _unavailable()

    ids = [r["chunk"] for r in refs if r.get("chunk")]
    chunks = {}
    if ids:
        docs = await retriever.retrieve_exact_chunks(
            chunk_ids=ids,
            partition_id=state["partition_id"],
            knowledge_base_ids=state["knowledge_base_ids"],
            document_ids=sorted(doc_ids),
        )
        chunks = {doc.metadata.get("chunk_id"): doc for doc in docs}
        if set(ids) != set(chunks):
            raise _unavailable()
    documents = {
        doc.id: doc
        for doc in await db.scalars(
            select(Document).where(
                Document.partition_id == state["partition_id"],
                Document.id.in_(doc_ids),
                Document.knowledge_base_id.in_(state["knowledge_base_ids"]),
                Document.status == "ready",
            )
        )
    }
    versions = {}
    for doc_id in doc_ids:
        if doc_id not in documents or documents[doc_id].error_code == "DELETE_CLEANUP_FAILED":
            raise _unavailable()
        version = await _authorized_version(
            db,
            state["partition_id"],
            doc_id,
            user_id=state["user_id"],
            knowledge_base_ids=state["knowledge_base_ids"],
            document_ids=doc_ids,
        )
        if version.kind != "document" or version.document_id != doc_id:
            raise _unavailable()
        versions[doc_id] = (version, await resolve_build(db, version))

    items: list[EvidenceDict] = []
    for ref in refs:
        doc_id = ref["document"]
        version, build = versions[doc_id]
        if (
            ref.get("file_hash") != version.sha256
            or ref.get("version") not in (None, version.id)
            or (
                ref.get("build")
                and (not build or build.id != ref["build"] or build.status == "failed")
            )
        ):
            raise _unavailable()
        if chunk_id := ref.get("chunk"):
            chunk = chunks[chunk_id]
            meta = chunk.metadata
            if (
                meta.get("document_id") != doc_id
                or meta.get("content_sha256") != ref["hash"]
                or meta.get("page") != ref.get("page")
            ):
                raise _unavailable()
            item = EvidenceDict(
                content=chunk.page_content,
                source_type="document",
                document_id=doc_id,
                chunk_id=chunk_id,
                content_sha256=ref["hash"],
                page=meta.get("page"),
                section=meta.get("section"),
                title=version.original_name,
                source_id="",
                evidence_id=document_evidence_id(doc_id, chunk_id, ref["hash"]),
            )
        else:
            span = await db.get(EvidenceSpan, ref.get("span"))
            if (
                not build
                or not span
                or span.source_version_id != version.id
                or span.parse_build_id != build.id
                or span.sha256 != ref["hash"]
                or span.locator.get("page") != ref.get("page")
            ):
                raise _unavailable()
            item = span_item(
                span, version.original_name, state["original_question"], build.coverage
            )
        if digest(item["content"]) != ref["hash"]:
            raise _unavailable()
        items.append(item)
    await pin_chunks(db, state, items)
    for ref, item in zip(refs, items, strict=True):
        if (
            ref.get("build") != item.get("parse_build_id")
            or ref.get("span") != item.get("span_id")
            or ref.get("version") != item.get("source_version_id")
        ):
            raise _unavailable()
    return items


def make_restore_evidence_node(db_factory, retriever):
    async def restore_evidence(state: RAGState) -> dict:
        start = time.monotonic()
        if state.get("failure_reason"):
            raise _unavailable()
        async with db_factory() as db:
            source = await db.get(AgentRun, state["retry_from_run_id"])
            run = await db.get(AgentRun, state["run_id"])
            if (
                not run
                or not source
                or not has_receipt(source)
                or run.status != "running"
                or run.user_message_id != source.user_message_id
                or source.partition_id != state["partition_id"]
                or source.requested_by != state["user_id"]
                or source.conversation_id != state["conversation_id"]
                or not same_scope(source.trace_json, state.get("selected_document_ids") or [])
                or not set(state["knowledge_base_ids"]) <= set(source.knowledge_base_ids_json)
                or state.get("retrieval_mode") != source.retrieval_mode
            ):
                raise _unavailable()
            receipt = source.trace_json[KEY]
            try:
                items = await _live_items(db, state, retriever, receipt)
            except (SourceNotFoundError, KeyError, ValueError, TypeError) as exc:
                raise _unavailable() from exc
        facts = EvidenceRuntimeFacts.from_mapping({"kept_doc": len(items), "total_doc": len(items)})
        return {
            "knowledge_policy": "strict_sources",
            "document_evidence": items,
            "relevant_evidence": items,
            "evidence_sufficient": not receipt.get("partial", False),
            "document_partial": bool(receipt.get("partial")),
            "intent": receipt["intent"],
            "answer_detail": receipt["detail"],
            "retrieval_scope": receipt["scope"],
            "evidence_runtime_facts": facts.as_dict(),
            "graded_keys": grade_keys(items),
            "trace": [
                {
                    "node": "restore_evidence",
                    "result": "success",
                    "count": len(items),
                    "duration_ms": int((time.monotonic() - start) * 1000),
                }
            ],
        }

    return restore_evidence
