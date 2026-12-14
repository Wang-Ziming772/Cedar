"""AgentService — runs the RAG agent graph and handles streaming SSE output.

- run(): Execute the full graph and return answer + citations + trace.
- run_stream(): Async generator yielding SSE event strings for the frontend.
- cancel_run(): Set a running AgentRun to cancelled.

Key design decisions:
- Answer-generation reasoning has its own SSE event and message field.
- Answer Markdown is streamed directly from the provider.
- Citation metadata is extracted, validated, and persisted after the body completes.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncGenerator
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from sqlalchemy import case, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import load_only

from app.agent.context_fast_path import (
    classify_context_action,
    should_supersede_pending_supplement,
)
from app.agent.evidence_retry import admit_retry
from app.agent.evidence_snapshot import (
    filter_snapshot_for_ready_documents,
    should_carry_document_snapshot,
    snapshot_to_document_evidence,
)
from app.agent.file_scope import blocked_history, checked_files, same_scope
from app.agent.nodes import _sanitize_trace
from app.agent.supplement_state import SupplementStateService
from app.core.config import settings
from app.core.conversation_title import title_from_message
from app.core.errors import (
    ANSWER_TIMEOUTS,
    AgentExecutionError,
    AppError,
    InvalidRetrievalModeError,
    PartitionNotFoundError,
    RequestTimeoutError,
    RunInProgressError,
    RunNotRetryableError,
)
from app.core.model_types import DeepSeekReasoningEffort
from app.db.models.agent_run import AgentRun
from app.db.models.conversation import Conversation
from app.db.models.document import Document
from app.db.models.message import Message
from app.llm.streaming import answer_stream


async def _saved_answer(
    db: AsyncSession,
    run: AgentRun,
    *,
    conversation_id: str,
    selected: list[str],
    retrieval_mode: str,
    knowledge_base_ids: list[str],
    retry_from_run_id: str | None,
    question: str,
) -> Message | None:
    """Replaying an idempotency key must not substitute an answer from another turn."""
    if not (
        run.status == "completed"
        and run.assistant_message_id
        and run.conversation_id == conversation_id
        and same_scope(run.trace_json, selected)
        and run.retrieval_mode == retrieval_mode
        and set(run.knowledge_base_ids_json) == set(knowledge_base_ids)
        and (run.trace_json or {}).get("retry_from_run_id") == retry_from_run_id
    ):
        return None
    same_turn = (
        Message.partition_id == run.partition_id,
        Message.conversation_id == conversation_id,
    )
    if not await db.scalar(select(Message.id).where(
        *same_turn,
        Message.id == run.user_message_id,
        Message.role == "user",
        Message.author_user_id == run.requested_by,
        Message.content == question,
    )):
        return None
    message = await db.scalar(select(Message).where(
        *same_turn, Message.id == run.assistant_message_id, Message.role == "assistant",
    ))
    if message and await blocked_history(
        db, run.partition_id, [message], knowledge_base_ids, selected
    ):
        return None
    return message


class AgentService:
    """Service for executing RAG agent runs with streaming support."""

    def __init__(
        self,
        graph: Any,
        db_session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        self._graph = graph
        self._db_session_factory = db_session_factory
        self._supplements = SupplementStateService()
        self._stream_cancellations: dict[str, asyncio.Event] = {}

    def signal_cancel(self, run_id: str) -> None:
        """Notify this process immediately after a scoped cancellation."""
        if event := self._stream_cancellations.get(run_id):
            event.set()

    # ── Public API ──────────────────────────────────────────────────

    async def run(
        self,
        *,
        partition_id: str,
        user_id: str,
        conversation_id: str,
        user_message: str,
        knowledge_base_ids: list[str],
        retrieval_mode: str,
        client_request_id: str,
        response_language: str = "zh-CN",
        reasoning_effort: DeepSeekReasoningEffort | None = None,
        allow_supplement: bool = False,
        continuation_of_run_id: str | None = None,
        document_ids: list[str] | None = None,
        retry_from_run_id: str | None = None,
    ) -> dict:
        """Execute the full RAG graph and return the result.

        Args:
            partition_id: The partition scope.
            user_id: The requesting user.
            conversation_id: The conversation to add messages to.
            user_message: The user's question/message text.
            knowledge_base_ids: KBs to search.
            retrieval_mode: "documents" (source-bound), "fallback" (smart
                enhancement), or "hybrid" (document-and-web research).
            client_request_id: Idempotency key from the client.

        Returns:
            {"answer": str, "citations": list, "trace": list}

        Raises:
            RunInProgressError: A run is already in progress.
            InvalidRetrievalModeError: The mode is invalid or web search disabled.
            RequestTimeoutError: The run exceeded the timeout.
        """
        # Validate mode
        _validate_mode(retrieval_mode)
        _validate_response_language(response_language)

        async with self._db_session_factory() as db:
            await self._claim_conversation(db, conversation_id)
            await self._require_conversation_owner(
                db, partition_id, user_id, conversation_id
            )
            selected = await checked_files(db, partition_id, knowledge_base_ids, document_ids)
            # Check idempotency
            existing = await db.execute(
                select(AgentRun).where(
                    AgentRun.partition_id == partition_id,
                    AgentRun.requested_by == user_id,
                    AgentRun.client_request_id == client_request_id,
                )
            )
            existing_run = existing.scalar_one_or_none()
            if existing_run:
                msg = await _saved_answer(
                    db, existing_run, conversation_id=conversation_id, selected=selected,
                    retrieval_mode=retrieval_mode, knowledge_base_ids=knowledge_base_ids,
                    retry_from_run_id=retry_from_run_id, question=user_message,
                )
                if msg:
                    return {
                        "run_id": existing_run.id,
                        "answer": msg.content,
                        "citations": msg.citations_json or [],
                        "trace": _sanitize_trace((existing_run.trace_json or {}).get("steps", [])),
                    }
                if existing_run.status in ("queued", "running"):
                    raise RunInProgressError(
                        "A run is already in progress for this request."
                    )
                raise RunNotRetryableError(
                    details={"run_id": existing_run.id, "status": existing_run.status}
                )

            # Check no running run for this conversation
            running = await db.execute(
                select(AgentRun).where(
                    AgentRun.conversation_id == conversation_id,
                    AgentRun.status.in_(["queued", "running"]),
                )
            )
            if running.scalar_one_or_none():
                raise RunInProgressError(
                    "A run is already in progress for this conversation."
                )

            context, reuse_message_id = await self._turn_context(
                db, partition_id=partition_id, user_id=user_id, conversation_id=conversation_id,
                user_message=user_message, knowledge_base_ids=knowledge_base_ids,
                selected=selected, retrieval_mode=retrieval_mode, allow_supplement=allow_supplement,
                continuation_of_run_id=continuation_of_run_id, retry_from_run_id=retry_from_run_id,
            )

            # Create user message and run
            run, pending_supplement, _ = await self._create_user_message_and_run(
                db, partition_id, user_id, conversation_id,
                user_message, knowledge_base_ids, retrieval_mode, client_request_id,
                context_action=context.get("context_action"),
                pending_supplement=context.get("context_supplement_request"), selected=selected,
                reuse_message_id=reuse_message_id, retry_from_run_id=retry_from_run_id,
            )

        # Build initial state
        context["context_supplement_request"] = pending_supplement
        initial_state = _build_initial_state(
            partition_id=partition_id,
            user_id=user_id,
            conversation_id=conversation_id,
            user_message=user_message,
            knowledge_base_ids=knowledge_base_ids,
            retrieval_mode=retrieval_mode,
            response_language=response_language,
            run_id=run.id,
            **context,
            allow_supplement=allow_supplement,
            continuation_of_run_id=continuation_of_run_id,
            selected=selected,
        )

        from app.verification.policy import bind_legacy_run

        if retry_from_run_id:
            initial_state["retry_from_run_id"] = retry_from_run_id
        bind_legacy_run(run.id)
        initial_state["request_deadline"] = time.monotonic() + settings.request_timeout_seconds
        thread_id = f"{partition_id}:{conversation_id}:{run.id}"
        config = {"configurable": {"thread_id": thread_id}}

        try:
            with answer_stream(reasoning_effort=reasoning_effort):
                final_state = await asyncio.wait_for(
                    self._graph.ainvoke(initial_state, config),
                    timeout=settings.request_timeout_seconds,
                )
        except TimeoutError:
            await self._mark_run_failed(run.id, "REQUEST_TIMEOUT")
            raise RequestTimeoutError(
                f"Request timed out after {settings.request_timeout_seconds}s."
            ) from None
        except asyncio.CancelledError:
            await asyncio.shield(self._mark_run_cancelled(run.id))
            raise
        except Exception as exc:
            error_code = getattr(exc, "code", "INTERNAL_ERROR")
            await self._mark_run_failed(run.id, error_code)
            raise

        if final_state.get("failure_reason"):
            error = ANSWER_TIMEOUTS.get(final_state.get("answer_timeout"), AgentExecutionError)
            await self._mark_run_failed(run.id, error.code)
            raise error(details={"run_id": run.id})

        if await self._is_cancelled(run.id):
            raise AgentExecutionError(details={"run_id": run.id})
        answer = final_state.get("draft_answer", "")
        citations = final_state.get("citations", [])
        trace = final_state.get("trace", [])

        return {
            "run_id": run.id,
            "answer": answer,
            "citations": citations,
            "trace": trace,
        }

    async def run_stream(
        self,
        *,
        partition_id: str,
        user_id: str,
        conversation_id: str,
        user_message: str,
        knowledge_base_ids: list[str],
        retrieval_mode: str,
        client_request_id: str,
        response_language: str = "zh-CN",
        reasoning_effort: DeepSeekReasoningEffort | None = None,
        allow_supplement: bool = False,
        continuation_of_run_id: str | None = None,
        document_ids: list[str] | None = None,
        retry_from_run_id: str | None = None,
    ) -> AsyncGenerator[str, None]:
        """Stream the RAG agent execution as SSE events.

        Yields SSE event strings:
          - event:run — run started (run_id, user_message_id)
          - event:status — stage transitions (node names)
          - event:reasoning — provider-native answer-generation reasoning deltas
          - event:token — provider-native answer text deltas
          - event:citations — final citations array
          - event:done — run completed (run_id, message_id, trace)
          - event:error — run failed

        Sends ": keep-alive\\n\\n" every 15 seconds while graph is executing.
        """
        # Validate mode
        try:
            _validate_mode(retrieval_mode)
            _validate_response_language(response_language)
        except InvalidRetrievalModeError as exc:
            yield _sse_event("error", {"code": exc.code, "message": str(exc)})
            return

        async with self._db_session_factory() as db:
            try:
                await self._claim_conversation(db, conversation_id)
                await self._require_conversation_owner(
                    db, partition_id, user_id, conversation_id
                )
                selected = await checked_files(db, partition_id, knowledge_base_ids, document_ids)
            except AppError as exc:
                yield _sse_event("error", {
                    "error": {"code": exc.code, "message": exc.error_message}
                })
                return
            # Check idempotency
            existing = await db.execute(
                select(AgentRun).where(
                    AgentRun.partition_id == partition_id,
                    AgentRun.requested_by == user_id,
                    AgentRun.client_request_id == client_request_id,
                )
            )
            existing_run = existing.scalar_one_or_none()
            if existing_run:
                msg = await _saved_answer(
                    db, existing_run, conversation_id=conversation_id, selected=selected,
                    retrieval_mode=retrieval_mode, knowledge_base_ids=knowledge_base_ids,
                    retry_from_run_id=retry_from_run_id, question=user_message,
                )
                if msg:
                    stored = existing_run.trace_json or {}
                    yield _sse_event("run", {
                        "run_id": existing_run.id,
                        "user_message_id": existing_run.user_message_id,
                    })
                    yield _sse_event("citations", {
                        "run_id": existing_run.id,
                        "items": msg.citations_json or [],
                    })
                    yield _sse_event("done", {
                        "run_id": existing_run.id,
                        "message_id": existing_run.assistant_message_id,
                        "final_answer": msg.content,
                        "fact_checks": (msg.trace_json or {}).get("fact_checks", []),
                        "evidence_path": stored.get("evidence_path"),
                        "trace": _sanitize_trace(stored.get("steps", [])),
                        "supplement": stored.get("supplement"),
                    })
                    return
                if existing_run.status in ("queued", "running"):
                    yield _sse_event("error", {
                        "code": "RUN_IN_PROGRESS",
                        "message": "A run is already in progress for this request.",
                    })
                    return
                yield _sse_event("error", {
                    "run_id": existing_run.id,
                    "error": {
                        "code": "RUN_NOT_RETRYABLE",
                        "message": (
                            "This request ID already belongs to a finished run. "
                            "Submit again with a new ID."
                        ),
                    },
                })
                return

            # Check no running run
            running = await db.execute(
                select(AgentRun).where(
                    AgentRun.conversation_id == conversation_id,
                    AgentRun.status.in_(["queued", "running"]),
                )
            )
            if running.scalar_one_or_none():
                yield _sse_event("error", {
                    "code": "RUN_IN_PROGRESS",
                    "message": "A run is already in progress for this conversation.",
                })
                return

            try:
                context, reuse_message_id = await self._turn_context(
                    db, partition_id=partition_id, user_id=user_id, conversation_id=conversation_id,
                    user_message=user_message, knowledge_base_ids=knowledge_base_ids,
                    selected=selected, retrieval_mode=retrieval_mode,
                    allow_supplement=allow_supplement, retry_from_run_id=retry_from_run_id,
                    continuation_of_run_id=continuation_of_run_id,
                )
            except AppError as exc:
                await db.rollback()
                yield _sse_event("error", {
                    "error": {"code": exc.code, "message": exc.error_message},
                })
                return

            # Create user message and run
            run, pending_supplement, conversation_title = await self._create_user_message_and_run(
                db, partition_id, user_id, conversation_id,
                user_message, knowledge_base_ids, retrieval_mode, client_request_id,
                context_action=context.get("context_action"),
                pending_supplement=context.get("context_supplement_request"), selected=selected,
                reuse_message_id=reuse_message_id, retry_from_run_id=retry_from_run_id,
            )

        # Emit run start. If the client disconnects while this first event is
        # suspended, the main graph try/finally below has not been entered yet.
        # Close the run here so a reserved supplement can be retried.
        advanced_past_run_event = False
        try:
            async with self._db_session_factory() as db:
                saved_messages = await db.scalar(
                    select(func.count(Message.id)).where(Message.conversation_id == conversation_id)
                )
            yield _sse_event("run", {
                "run_id": run.id,
                "user_message_id": run.user_message_id,
                "message_count": saved_messages,
                "conversation_title": conversation_title,
            })
            advanced_past_run_event = True
        finally:
            if not advanced_past_run_event:
                await asyncio.shield(self._mark_run_cancelled(run.id))

        # Build initial state
        context["context_supplement_request"] = pending_supplement
        initial_state = _build_initial_state(
            partition_id=partition_id,
            user_id=user_id,
            conversation_id=conversation_id,
            user_message=user_message,
            knowledge_base_ids=knowledge_base_ids,
            retrieval_mode=retrieval_mode,
            response_language=response_language,
            run_id=run.id,
            **context,
            allow_supplement=allow_supplement,
            continuation_of_run_id=continuation_of_run_id,
            selected=selected,
        )

        from app.verification.policy import bind_legacy_run

        if retry_from_run_id:
            initial_state["retry_from_run_id"] = retry_from_run_id
        bind_legacy_run(run.id)
        initial_state["request_deadline"] = time.monotonic() + settings.request_timeout_seconds
        thread_id = f"{partition_id}:{conversation_id}:{run.id}"
        config = {"configurable": {"thread_id": thread_id}}

        graph_task: asyncio.Task | None = None
        graph_result_received = False
        output_queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        answer_streamed = False

        async def execute_graph() -> dict:
            """Run LangGraph and publish newly completed, sanitized trace entries."""
            if not hasattr(self._graph, "astream"):
                return await self._graph.ainvoke(initial_state, config)

            final_snapshot: dict = initial_state
            seen_trace_entries = 0
            async for snapshot in self._graph.astream(
                initial_state, config, stream_mode="values"
            ):
                if not isinstance(snapshot, dict):
                    continue
                final_snapshot = snapshot
                trace_entries = snapshot.get("trace", [])
                for entry in _sanitize_trace(trace_entries[seen_trace_entries:]):
                    output_queue.put_nowait(("progress", entry))
                    active_progress = _active_progress_after_trace(run.id, entry)
                    if active_progress is not None:
                        output_queue.put_nowait(("active_progress", active_progress))
                seen_trace_entries = len(trace_entries)
            return final_snapshot

        cancelled = asyncio.Event()
        self._stream_cancellations[run.id] = cancelled
        try:
            yield _sse_event("status", {
                "run_id": run.id,
                "stage": "starting",
                "label": "正在检查知识范围与任务状态",
                "state": "active",
            })
            with answer_stream(
                lambda kind, chunk: output_queue.put_nowait((kind, chunk)),
                reasoning_effort=reasoning_effort,
            ):
                graph_task = asyncio.create_task(execute_graph())

            keep_alive_interval = settings.sse_keep_alive_interval_seconds
            last_keep_alive = time.monotonic()
            started_waiting = last_keep_alive
            current_detail = "正在检查知识范围与任务状态"
            deadline = initial_state["request_deadline"]
            next_cancel_check = 0.0

            while not graph_task.done() or not output_queue.empty():
                if time.monotonic() >= next_cancel_check:
                    # Poll the database for cancellation/deletion by another process.
                    # Local stop requests use the event, even during a burst of tokens.
                    if await self._is_cancelled(run.id):
                        cancelled.set()
                    next_cancel_check = time.monotonic() + 0.15
                if cancelled.is_set():
                    graph_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await graph_task
                    yield _sse_event("cancelled", {"run_id": run.id})
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    graph_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await graph_task
                    raise TimeoutError
                elapsed = time.monotonic() - last_keep_alive
                if elapsed >= keep_alive_interval:
                    waited_seconds = int(time.monotonic() - started_waiting)
                    yield _sse_event("status", {
                        "run_id": run.id,
                        "stage": "waiting",
                        "label": "任务仍在运行",
                        "detail": f"{current_detail} · 已等待 {waited_seconds} 秒",
                        "state": "active",
                    })
                    last_keep_alive = time.monotonic()
                try:
                    event_kind, event_payload = await asyncio.wait_for(
                        output_queue.get(),
                        timeout=min(
                            settings.sse_progress_poll_interval_seconds,
                            remaining,
                        ),
                    )
                    if cancelled.is_set():
                        yield _sse_event("cancelled", {"run_id": run.id})
                        return
                    if event_kind == "reasoning":
                        current_detail = "模型正在思考"
                        yield _sse_event("reasoning", {"run_id": run.id, "text": event_payload})
                    elif event_kind == "token":
                        if not answer_streamed:
                            # `generate_answer` only enters the LangGraph trace once the
                            # provider stream has finished. Tell the client immediately
                            # when the first visible answer token arrives, otherwise its
                            # progress UI misleadingly remains on the previous retrieval
                            # stage throughout answer generation.
                            current_detail = "正在生成回答"
                            yield _sse_event("status", {
                                "run_id": run.id,
                                "stage": "streaming_answer",
                                "label": "正在生成回答",
                                "detail": current_detail,
                                "state": "active",
                            })
                        answer_streamed = True
                        yield _sse_event(
                            "token", {"run_id": run.id, "text": event_payload}
                        )
                    elif event_kind == "active_progress":
                        current_detail = event_payload["detail"]
                        yield _sse_event("status", event_payload)
                    else:
                        public_progress = _public_progress_event(run.id, event_payload)
                        current_detail = public_progress["detail"]
                        yield _sse_event("status", public_progress)
                except TimeoutError:
                    continue

            final_state = graph_task.result()
            graph_result_received = True

        except TimeoutError:
            await self._mark_run_failed(run.id, "REQUEST_TIMEOUT")
            yield _sse_event("error", {
                "run_id": run.id,
                "error": {
                    "code": "REQUEST_TIMEOUT",
                    "message": f"Request timed out after {settings.request_timeout_seconds}s.",
                },
            })
            return
        except asyncio.CancelledError:
            await asyncio.shield(self._mark_run_cancelled(run.id))
            raise
        except Exception as exc:
            error_code = getattr(exc, "code", "INTERNAL_ERROR")
            await self._mark_run_failed(run.id, error_code)
            yield _sse_event("error", {
                "run_id": run.id,
                "error": {
                    "code": error_code,
                    "message": (exc.error_message if isinstance(exc, AppError)
                                else AgentExecutionError.message),
                },
            })
            return
        finally:
            self._stream_cancellations.pop(run.id, None)
            if graph_task is not None and not graph_task.done():
                graph_task.cancel()
                with suppress(asyncio.CancelledError):
                    await graph_task
            if not graph_result_received:
                await asyncio.shield(self._mark_run_cancelled(run.id))

        if final_state.get("failure_reason"):
            error = ANSWER_TIMEOUTS.get(final_state.get("answer_timeout"), AgentExecutionError)
            await self._mark_run_failed(run.id, error.code)
            yield _sse_event("error", {
                "run_id": run.id,
                "error": {
                    "code": error.code,
                    "message": error.message,
                },
            })
            return

        if await self._is_cancelled(run.id):
            yield _sse_event("cancelled", {"run_id": run.id})
            return
        async with self._db_session_factory() as db:
            stored = (await db.execute(
                select(
                    Message, AgentRun.trace_json,
                    select(func.count(Message.id))
                    .where(Message.conversation_id == conversation_id)
                    .correlate(None).scalar_subquery(),
                )
                .join(AgentRun, AgentRun.assistant_message_id == Message.id)
                .where(AgentRun.id == run.id, AgentRun.status == "completed")
            )).first()
        if stored is None:
            yield _sse_event("cancelled", {"run_id": run.id})
            return
        assistant, stored_trace, message_count = stored
        citations = assistant.citations_json or []
        safe_trace = _sanitize_trace(final_state.get("trace", []))
        if stored_trace is None:
            safe_trace = []

        # Deterministic templates do not call a model stream, but still need one body event.
        answer = assistant.content
        if answer and not answer_streamed:
            yield _sse_event("token", {"run_id": run.id, "text": answer})

        # Yield citations
        yield _sse_event("citations", {
            "run_id": run.id,
            "items": citations,
        })

        # Yield done
        yield _sse_event("done", {
            "run_id": run.id,
            "message_id": assistant.id,
            "message_count": message_count,
            "final_answer": answer,
            "fact_checks": (assistant.trace_json or {}).get("fact_checks", []),
            "evidence_path": (stored_trace or {}).get("evidence_path"),
            "trace": safe_trace,
            "supplement": final_state.get("supplement_request"),
        })

    async def cancel_run(self, run_id: str) -> None:
        """Cancel a running agent run by setting its status to cancelled."""
        async with self._db_session_factory() as db:
            from sqlalchemy import update as sa_update

            await db.execute(
                sa_update(AgentRun)
                .where(
                    AgentRun.id == run_id,
                    AgentRun.status.in_(["queued", "running"]),
                )
                .values(
                    status="cancelled",
                    finished_at=datetime.now(UTC),
                    error_code="CANCELLED",
                )
            )
            await self._supplements.release_by_consumer_run(
                db, consumer_run_id=run_id
            )
            await db.commit()
        self.signal_cancel(run_id)

    # ── Internal Helpers ─────────────────────────────────────────────

    async def _turn_context(
        self, db: AsyncSession, *, partition_id: str, user_id: str, conversation_id: str,
        user_message: str, knowledge_base_ids: list[str], selected: list[str],
        retrieval_mode: str, continuation_of_run_id: str | None,
        retry_from_run_id: str | None, allow_supplement: bool,
    ) -> tuple[dict, str | None]:
        if retry_from_run_id:
            if allow_supplement or continuation_of_run_id:
                raise RunNotRetryableError("复用已保存证据时无法追加其他来源。")
            message_id = await admit_retry(
                db, source_id=retry_from_run_id, partition_id=partition_id, user_id=user_id,
                conversation_id=conversation_id, content=user_message, mode=retrieval_mode,
                knowledge_base_ids=knowledge_base_ids, selected=selected,
            )
            # Do not copy a partial answer, stale conversation text, or user prompt into history.
            return {}, message_id

        history = await self._load_recent_messages(
            db, partition_id, conversation_id,
            selected=selected, knowledge_base_ids=knowledge_base_ids,
        )
        context_snapshot = await self._load_context_snapshot(
            db, partition_id, conversation_id,
            selected=selected, knowledge_base_ids=knowledge_base_ids,
        )
        pending_supplement = context_snapshot["supplement_request"]
        explicit_continuation = bool(
            continuation_of_run_id
            and pending_supplement
            and continuation_of_run_id
            == pending_supplement.get("source_run_id")
        )
        context_action = classify_context_action(
            user_message,
            has_prior_answer=bool(context_snapshot["answer"]),
            pending_supplement=bool(pending_supplement),
            explicit_continuation=explicit_continuation,
        )
        prior_document_evidence = (
            await self._filter_prior_document_evidence(
                db,
                partition_id=partition_id,
                knowledge_base_ids=knowledge_base_ids,
                snapshot=context_snapshot["document_evidence_snapshot"], selected=selected,
            )
            if should_carry_document_snapshot(user_message)
            else []
        )
        supplement = context_action == "supplement"
        return {
            "messages": history,
            "context_action": context_action,
            "context_supplement_request": pending_supplement,
            "context_source_answer": context_snapshot[
                "supplement_answer" if supplement else "answer"
            ],
            "context_source_citations": context_snapshot[
                "supplement_citations" if supplement else "citations"
            ],
            "context_source_retrieval_mode": context_snapshot[
                "supplement_retrieval_mode" if supplement else "retrieval_mode"
            ],
            "prior_document_evidence": prior_document_evidence,
        }, None

    async def _create_user_message_and_run(
        self,
        db: AsyncSession,
        partition_id: str,
        user_id: str,
        conversation_id: str,
        user_message: str,
        knowledge_base_ids: list[str],
        retrieval_mode: str,
        client_request_id: str,
        *,
        context_action: str | None = None,
        pending_supplement: dict[str, Any] | None = None,
        selected: list[str] | None = None,
        reuse_message_id: str | None = None,
        retry_from_run_id: str | None = None,
    ) -> tuple[AgentRun, dict[str, Any] | None, str]:
        """Save the user message, run, and first-message title in one transaction."""
        now = datetime.now(UTC)

        if reuse_message_id is None:
            msg = Message(
                partition_id=partition_id,
                conversation_id=conversation_id,
                author_user_id=user_id,
                role="user",
                content=user_message,
                citations_json=[],
                trace_json={
                    "context_kb_ids": knowledge_base_ids,
                    **({"document_ids": selected} if selected else {}),
                },
                created_at=now,
            )
            db.add(msg)
            await db.flush()
            reuse_message_id = msg.id

        trace: dict[str, Any] = {"document_ids": selected} if selected else {}
        if retry_from_run_id:
            trace["retry_from_run_id"] = retry_from_run_id
        run = AgentRun(
            partition_id=partition_id,
            conversation_id=conversation_id,
            requested_by=user_id,
            client_request_id=client_request_id,
            user_message_id=reuse_message_id,
            knowledge_base_ids_json=knowledge_base_ids,
            retrieval_mode=retrieval_mode,
            trace_json=trace or None,
            status="running",
            started_at=now,
            created_at=now,
        )
        db.add(run)
        await db.flush()

        if context_action == "supplement" and pending_supplement:
            reserved = await self._supplements.reserve(
                db,
                pending=pending_supplement,
                reserved_by_run_id=run.id,
            )
            if reserved is None:
                await db.rollback()
                raise RunInProgressError(
                    "The pending supplement was already reserved or completed."
                )
            pending_supplement = reserved
        elif pending_supplement and should_supersede_pending_supplement(user_message):
            await self._supplements.supersede(
                db,
                pending=pending_supplement,
                superseded_by_run_id=run.id,
            )
            pending_supplement = None

        touch_conversation = (
            update(Conversation)
            .where(Conversation.id == conversation_id)
            .values(updated_at=now)
        )
        title = title_from_message(user_message)
        if title:
            touch_conversation = touch_conversation.values(
                title=case((Conversation.title_pending, title), else_=Conversation.title),
                title_pending=False,
            )
        updated = await db.execute(touch_conversation.returning(Conversation.title))
        conversation_title = updated.scalar_one()
        await db.commit()

        return run, pending_supplement, conversation_title

    @staticmethod
    async def _require_conversation_owner(
        db: AsyncSession,
        partition_id: str,
        user_id: str,
        conversation_id: str,
    ) -> None:
        result = await db.scalar(
            select(Conversation.id).where(
                Conversation.id == conversation_id,
                Conversation.partition_id == partition_id,
                Conversation.created_by == user_id,
            )
        )
        if result is None:
            raise PartitionNotFoundError()

    async def _mark_run_failed(self, run_id: str, error_code: str) -> None:
        """Mark a run as failed."""
        async with self._db_session_factory() as db:
            from sqlalchemy import update as sa_update

            await db.execute(
                sa_update(AgentRun)
                .where(
                    AgentRun.id == run_id,
                    AgentRun.status.in_(["queued", "running"]),
                )
                .values(
                    status="failed",
                    error_code=error_code,
                    finished_at=datetime.now(UTC),
                )
            )
            await self._supplements.release_by_consumer_run(
                db, consumer_run_id=run_id
            )
            await db.commit()

    async def _claim_conversation(self, db: AsyncSession, conversation_id: str) -> None:
        """Serialize admission and release stale pre-workbench requests beyond their deadline."""
        await db.execute(text("BEGIN IMMEDIATE"))
        deadline = datetime.now(UTC) - timedelta(seconds=settings.request_timeout_seconds + 60)
        stale_ids = (await db.scalars(update(AgentRun).where(
            AgentRun.conversation_id == conversation_id,
            AgentRun.status.in_(("queued", "running")),
            func.coalesce(AgentRun.started_at, AgentRun.created_at) < deadline,
        ).values(status="failed", error_code="REQUEST_INTERRUPTED",
                 finished_at=datetime.now(UTC)).returning(AgentRun.id))).all()
        for stale_id in stale_ids:
            await self._supplements.release_by_consumer_run(db, consumer_run_id=stale_id)

    async def _mark_run_cancelled(self, run_id: str) -> None:
        """Mark an interrupted run as cancelled without overriding a final state."""
        async with self._db_session_factory() as db:
            from sqlalchemy import update as sa_update

            await db.execute(
                sa_update(AgentRun)
                .where(
                    AgentRun.id == run_id,
                    AgentRun.status.in_(["queued", "running"]),
                )
                .values(
                    status="cancelled",
                    error_code="CANCELLED",
                    finished_at=datetime.now(UTC),
                )
            )
            await self._supplements.release_by_consumer_run(
                db, consumer_run_id=run_id
            )
            await db.commit()

    async def _load_recent_messages(
        self,
        db: AsyncSession,
        partition_id: str,
        conversation_id: str,
        limit: int | None = None,
        *,
        selected: list[str] | None = None,
        knowledge_base_ids: list[str] | None = None,
    ) -> list[BaseMessage]:
        """Load persisted conversation turns before the current user message."""
        history_limit = (
            settings.conversation_history_messages if limit is None else limit
        )
        if history_limit <= 0:
            return []
        result = await db.execute(
            select(Message)
            .options(load_only(
                Message.role, Message.content, Message.trace_json, Message.citations_json
            ))
            .where(
                Message.partition_id == partition_id,
                Message.conversation_id == conversation_id,
            )
            # Imported turns can share a timestamp. Resolve the answer before
            # its question so an inaccessible turn also cuts off that prompt.
            .order_by(
                Message.created_at.desc(), (Message.role == "assistant").desc(), Message.id.desc()
            )
            .limit(history_limit)
        )
        recent = list(result.scalars().all())
        blocked = await blocked_history(
            db, partition_id, recent, knowledge_base_ids, selected or []
        ) if knowledge_base_ids is not None else set()
        messages: list[BaseMessage] = []
        for item in recent:
            if item.id in blocked or not same_scope(item.trace_json, selected or []):
                # A prompt on the other side of an unavailable answer is not
                # the previous question for a short follow-up.
                break
            if item.role == "user":
                messages.append(HumanMessage(content=item.content))
            elif item.role == "assistant":
                messages.append(AIMessage(content=item.content))
        return list(reversed(messages))

    async def _load_context_snapshot(
        self,
        db: AsyncSession,
        partition_id: str,
        conversation_id: str,
        *,
        selected: list[str] | None = None,
        knowledge_base_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Load the latest answer plus the newest authoritative supplement action."""
        result = await db.execute(
            select(Message)
            .where(
                Message.partition_id == partition_id,
                Message.conversation_id == conversation_id,
                Message.role == "assistant",
            )
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(1)
        )
        message = result.scalar_one_or_none()
        if message and (
            not same_scope(message.trace_json, selected or [])
            or (knowledge_base_ids is not None and await blocked_history(
                db, partition_id, [message], knowledge_base_ids, selected or []
            ))
        ):
            message = None
        document_evidence_snapshot: dict[str, object] | None = None
        source_retrieval_mode: str | None = None
        if message is not None:
            snapshot_result = await db.execute(
                select(AgentRun.trace_json, AgentRun.retrieval_mode)
                .where(
                    AgentRun.partition_id == partition_id,
                    AgentRun.conversation_id == conversation_id,
                    AgentRun.status == "completed",
                    AgentRun.assistant_message_id == message.id,
                )
                .order_by(AgentRun.finished_at.desc(), AgentRun.created_at.desc())
                .limit(1)
            )
            snapshot_row = snapshot_result.one_or_none()
            trace_json = snapshot_row[0] if snapshot_row is not None else None
            source_retrieval_mode = (
                str(snapshot_row[1]) if snapshot_row is not None else None
            )
            if isinstance(trace_json, dict):
                snapshot = trace_json.get("document_evidence_snapshot")
                if isinstance(snapshot, dict):
                    document_evidence_snapshot = snapshot

        pending = await self._supplements.load_latest_pending(
            db,
            partition_id=partition_id,
            conversation_id=conversation_id,
            knowledge_base_ids=knowledge_base_ids,
            selected=selected or [],
        )
        if pending and not same_scope(pending, selected or []):
            pending = None
        return {
            "answer": message.content if message else "",
            "citations": list(message.citations_json or []) if message else [],
            "retrieval_mode": source_retrieval_mode,
            "supplement_request": pending["supplement"] if pending else None,
            "supplement_answer": pending["answer"] if pending else "",
            "supplement_citations": pending["citations"] if pending else [],
            "supplement_retrieval_mode": pending["retrieval_mode"] if pending else None,
            "document_evidence_snapshot": document_evidence_snapshot,
        }

    async def _filter_prior_document_evidence(
        self,
        db: AsyncSession,
        *,
        partition_id: str,
        knowledge_base_ids: list[str],
        snapshot: object,
        selected: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Reuse a prior citation only while its document is still selected and ready."""

        if not knowledge_base_ids:
            return []
        hydrated = snapshot_to_document_evidence(snapshot)
        document_ids = {
            str(item.get("document_id") or "")
            for item in hydrated
            if item.get("document_id")
        }
        if selected:
            document_ids.intersection_update(selected)
        if not document_ids:
            return []
        conditions = [
            Document.id.in_(document_ids),
            Document.partition_id == partition_id,
            Document.status == "ready",
        ]
        conditions.append(Document.knowledge_base_id.in_(knowledge_base_ids))
        ready_ids = (
            await db.execute(select(Document.id).where(*conditions))
        ).scalars().all()
        return filter_snapshot_for_ready_documents(hydrated, ready_ids)

    async def _is_cancelled(self, run_id: str) -> bool:
        """Check cancellation from another request without sharing a session."""
        async with self._db_session_factory() as db:
            result = await db.execute(
                select(AgentRun.status).where(AgentRun.id == run_id)
            )
            return result.scalar_one_or_none() in (None, "cancelled")

# ═══════════════════════════════════════════════════════════════════════
# Module helpers
# ═══════════════════════════════════════════════════════════════════════


def _validate_mode(retrieval_mode: str) -> None:
    """Validate the retrieval mode."""
    if retrieval_mode not in ("documents", "fallback", "hybrid"):
        raise InvalidRetrievalModeError(
            f"Invalid retrieval mode: {retrieval_mode}"
        )
    if retrieval_mode in ("fallback", "hybrid") and not settings.web_search_enabled:
        raise InvalidRetrievalModeError(
            "Web search is disabled. Use 'documents' mode."
        )


def _validate_response_language(response_language: str) -> None:
    """Validate the language explicitly selected in the interface."""
    if response_language not in ("zh-CN", "en", "ja", "fr"):
        raise InvalidRetrievalModeError("Unsupported response language.")


def _build_initial_state(
    *,
    partition_id: str,
    user_id: str,
    conversation_id: str,
    user_message: str,
    knowledge_base_ids: list[str],
    retrieval_mode: str,
    run_id: str,
    messages: list[BaseMessage] | None = None,
    response_language: str = "zh-CN",
    allow_supplement: bool = False,
    continuation_of_run_id: str | None = None,
    context_action: str | None = None,
    context_source_answer: str = "",
    context_source_citations: list[dict] | None = None,
    context_source_retrieval_mode: str | None = None,
    context_supplement_request: dict[str, object] | None = None,
    prior_document_evidence: list[dict] | None = None,
    selected: list[str] | None = None,
) -> dict:
    """Build the initial RAGState dict for graph invocation."""
    return {
        "messages": messages or [],
        "user_id": user_id,
        "partition_id": partition_id,
        "conversation_id": conversation_id,
        "knowledge_base_ids": knowledge_base_ids,
        "selected_document_ids": selected or [],
        "retrieval_mode": retrieval_mode,
        "response_language": response_language,
        "available_document_names": [],
        "available_documents": [],
        "named_document_resolution": {
            "status": "none",
            "document_ids": [],
            "document_names": [],
            "protected_aliases": [],
        },
        "named_document_status": "none",
        "target_document_ids": [],
        "target_document_names": [],
        "protected_aliases": [],
        "source_lock": "none",
        "allow_supplement": allow_supplement,
        "continuation_of_run_id": continuation_of_run_id,
        "supplement_request": None,
        "context_action": context_action,
        "context_source_answer": context_source_answer,
        "context_source_citations": context_source_citations or [],
        "context_source_retrieval_mode": context_source_retrieval_mode,
        "context_supplement_request": context_supplement_request,
        "original_question": user_message,
        "standalone_question": user_message,
        "intent": "knowledge_query",
        "requires_document_retrieval": True,
        "retrieval_scope": "focused",
        "answer_detail": "standard",
        "knowledge_policy": "model_primary",
        "task_type": "analysis",
        "answer_sections": [],
        "needs_fresh_information": False,
        "web_search_required": False,
        "document_queries": [],
        "web_queries": [],
        "document_evidence": [],
        "prior_document_evidence": prior_document_evidence or [],
        "web_evidence": [],
        "relevant_evidence": [],
        "document_retrieval_round": 0,
        "web_search_round": 0,
        "web_attempted": False,
        "web_search_performed": False,
        "web_search_failed": False,
        "evidence_runtime_facts": {},
        "rewrite_count": 0,
        "evidence_sufficient": False,
        "draft_answer": "",
        "citations": [],
        "citation_valid": False,
        "failure_reason": None,
        "trace": [],
        "run_id": run_id,
    }


_REACT_ACTION_LABELS = {
    "search_documents": ("知识库检索已完成", "正在检索知识库"),
    "expand_document": ("文档上下文已读取", "正在查看原文上下文"),
    "search_web": ("候选网页已找到", "正在查找公开来源"),
    "open_web_source": ("网页原文已读取", "正在打开并保存网页原文"),
    "find_in_source": ("已在原文中查找", "正在查找指定版本内的文字"),
}


def _public_progress_event(run_id: str, trace_entry: dict) -> dict:
    """Convert a sanitized graph trace entry into user-facing progress."""
    node = trace_entry.get("node", "unknown")
    labels = {
        "validate_scope": ("知识范围已确认", "正在理解问题"),
        "restore_evidence": ("已重新核对本地证据", "正在组织回答"),
        "prepare_question": ("问题已理解", "正在规划检索"),
        "react_decision": ("已确定取证动作", "正在根据证据规划下一步"),
        "react_action": ("取证动作已处理", "正在判断现有证据是否充分"),
        "plan_document_queries": ("文档检索计划已生成", "正在检索知识库"),
        "retrieve_documents": ("文档检索已完成", "正在评估证据质量"),
        "grade_document_evidence": ("文档证据已评估", "正在确定下一步"),
        "rewrite_document_queries": ("检索词已优化", "正在重新检索"),
        "decide_web_search": ("补充检索策略已确定", "正在准备网络检索"),
        "plan_web_queries": ("网络检索计划已生成", "正在搜索网络来源"),
        "web_search": ("网络检索已完成", "正在合并证据"),
        "grade_and_merge_evidence": ("多来源证据已评估", "正在组织回答"),
        "generate_answer": ("回答正文已生成", "正在整理引用"),
        "extract_citations": ("引用信息已整理", "正在校验引用"),
        "validate_citations": ("引用已校验", "正在确认最终结果"),
        "repair_answer": ("回答已修订", "正在复核结果"),
        "direct_response": ("回答已生成", "正在保存结果"),
        "context_response": ("上下文回答已生成", "正在保存结果"),
        "insufficient_response": ("证据不足", "正在生成说明"),
        "persist_result": ("结果已保存", "准备输出回答"),
    }
    label, detail = labels.get(node, ("处理步骤已完成", "正在继续分析"))
    metrics = {
        key: value
        for key, value in trace_entry.items()
        if key not in {"node", "duration_ms"}
    }

    if node == "validate_scope":
        detail = f"{metrics.get('ready', 0)} 个知识库可用于检索"
    elif node == "react_decision" and metrics.get("stop_reason"):
        label, detail = "取证已结束", "正在筛选可用于回答的证据"
    elif node == "react_action":
        action_label = _REACT_ACTION_LABELS.get(str(metrics.get("action", "")))
        if metrics.get("result") == "reused":
            label, detail = "沿用已有取证结果", "这个动作在本轮已经执行过"
        elif metrics.get("result") not in {"ok", "empty"}:
            label, detail = "取证动作未完成", "将根据已有证据决定是否继续"
        elif action_label is not None:
            label = action_label[0]
            unit = "个候选网页" if metrics.get("action") == "search_web" else "条原文片段"
            detail = f"获得 {metrics.get('result_count', 0)} {unit}"
    elif node in {"plan_document_queries", "rewrite_document_queries", "plan_web_queries"}:
        detail = f"已生成 {metrics.get('query_count', 0)} 个检索查询"
    elif node == "retrieve_documents":
        detail = f"找到 {metrics.get('result_count', 0)} 个候选片段，正在筛选"
    elif node == "grade_document_evidence":
        detail = (
            f"保留 {metrics.get('relevant', 0)}/{metrics.get('total', 0)} 个相关片段"
        )
    elif node == "web_search":
        if metrics.get("result") == "failure":
            label = "网络检索失败"
            detail = "网络来源暂时不可用，本次请求未采用网络证据"
        elif metrics.get("result") == "skipped":
            label = "网络检索不可用"
            detail = "当前未启用网络检索，本次请求未采用网络证据"
        else:
            detail = f"获得 {metrics.get('result_count', 0)} 个网络结果"
    elif node == "grade_and_merge_evidence":
        if metrics.get("web_search_performed"):
            kept_web = int(metrics.get("kept_web", 0))
            kept_official = int(metrics.get("kept_official", 0))
            if metrics.get("web_search_failed"):
                detail = "网络检索尝试失败，本次请求未采用网络证据"
            elif not metrics.get("official_requirement_met", True):
                detail = "已完成网络检索，但未找到符合要求的官方来源"
            elif kept_web == 0:
                detail = "已完成网络检索，但没有网页通过相关性与质量门槛"
            elif kept_official > 0:
                detail = (
                    f"采用 {kept_web} 条网络证据，其中 {kept_official} 条官方来源"
                )
            else:
                detail = f"采用 {kept_web} 条符合条件的网络证据"
        else:
            detail = f"保留 {metrics.get('relevant', 0)} 条可用证据"
    elif node == "generate_answer":
        detail = "正文流式输出已完成，正在整理来源信息"
    elif node == "extract_citations":
        detail = f"整理出 {metrics.get('citation_count', 0)} 条引用，正在校验"
    elif node == "validate_citations" and not metrics.get("valid", False):
        label = "引用校验未通过"
        detail = "正在修订不受证据支持的内容"

    stage = node
    if node == "react_action" and isinstance(metrics.get("action_count"), int):
        stage = f"react_action_{metrics['action_count']}"
    return {
        "run_id": run_id,
        "stage": stage,
        "label": label,
        "detail": detail,
        "state": "complete",
        "duration_ms": trace_entry.get("duration_ms", 0),
        "metrics": metrics,
    }


def _active_progress_after_trace(run_id: str, trace_entry: dict) -> dict | None:
    """Expose long-running graph work immediately after its predecessor completes."""
    if trace_entry.get("node") == "react_decision":
        action_label = _REACT_ACTION_LABELS.get(str(trace_entry.get("action", "")))
        if action_label is not None:
            count = trace_entry.get("action_count")
            return {
                "run_id": run_id,
                "stage": f"react_action_{count + 1}" if isinstance(count, int) else "react_action",
                "label": action_label[1],
                "detail": action_label[1],
                "state": "active",
            }
    if trace_entry.get("node") != "web_search":
        return None
    return {
        "run_id": run_id,
        "stage": "grade_and_merge_evidence",
        "label": "正在筛选网络证据",
        "detail": "正在筛选与问题相关的网络来源",
        "state": "active",
    }


def _sse_event(event: str, data: dict | str) -> str:
    """Format an SSE event string."""
    data_str = (
        json.dumps(data, ensure_ascii=False, default=str)
        if isinstance(data, dict)
        else data
    )
    lines: list[str] = []
    if event:
        lines.append(f"event: {event}")
    for line in data_str.split("\n"):
        lines.append(f"data: {line}")
    lines.append("")
    return "\n".join(lines) + "\n"
