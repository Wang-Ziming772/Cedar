"""Application-scoped construction of the RAG graph and its dependencies."""

from __future__ import annotations

import asyncio
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from threading import Lock
from typing import Any

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.agent.graph import build_graph
from app.agent.service import AgentService
from app.core.config import settings
from app.core.logging import get_logger
from app.db.session import async_session
from app.retrieval.fusion import HybridRetriever
from app.web_search.service import WebSearchService

_agent_service: AgentService | None = None
_checkpointer_context: AbstractAsyncContextManager[Any] | None = None
_checkpointer: AsyncSqliteSaver | None = None
logger = get_logger(__name__)


class _LazyGraph:
    """Keep model clients and their optional tokenizer off the startup path."""

    def __init__(self, checkpointer: AsyncSqliteSaver) -> None:
        self._checkpointer = checkpointer
        self._graph: Any = None
        self._lock = Lock()

    def _build(self) -> Any:
        with self._lock:
            if self._graph is None:
                self._graph = build_graph(
                    db_session_factory=async_session,
                    hybrid_retriever=HybridRetriever(),
                    web_search_service=WebSearchService(),
                    checkpointer=self._checkpointer,
                )
            return self._graph

    async def ainvoke(self, *args: Any, **kwargs: Any) -> dict:
        graph = self._graph or await asyncio.to_thread(self._build)
        return await graph.ainvoke(*args, **kwargs)

    async def astream(self, *args: Any, **kwargs: Any):
        graph = self._graph or await asyncio.to_thread(self._build)
        async for item in graph.astream(*args, **kwargs):
            yield item


async def start_agent_runtime() -> None:
    """Create the application-scoped graph and async SQLite checkpointer."""
    global _agent_service, _checkpointer, _checkpointer_context
    if _agent_service is not None:
        return

    checkpoint_dir = settings.data_path / "checkpoints"
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_path = Path(checkpoint_dir, "agent_checkpoints.db")

    context = AsyncSqliteSaver.from_conn_string(str(checkpoint_path))
    checkpointer = await context.__aenter__()
    try:
        await checkpointer.setup()
        graph = _LazyGraph(checkpointer)
    except Exception:
        await context.__aexit__(None, None, None)
        raise

    _checkpointer_context = context
    _checkpointer = checkpointer
    _agent_service = AgentService(graph=graph, db_session_factory=async_session)


async def stop_agent_runtime() -> None:
    """Close the checkpointer connection on application shutdown."""
    global _agent_service, _checkpointer, _checkpointer_context
    context = _checkpointer_context
    _agent_service = None
    _checkpointer = None
    _checkpointer_context = None
    if context is not None:
        await context.__aexit__(None, None, None)


def get_agent_service() -> AgentService:
    """Return the runtime initialized by the FastAPI lifespan."""
    if _agent_service is None:
        raise RuntimeError("Agent runtime has not been initialized.")
    return _agent_service


def notify_cancel(run_id: str) -> None:
    if _agent_service is not None:
        _agent_service.signal_cancel(run_id)


async def delete_conversation_checkpoints(
    partition_id: str, conversation_id: str, run_ids: list[str],
) -> None:
    """Best-effort removal of LangGraph threads owned by a deleted conversation."""
    checkpointer = _checkpointer
    if checkpointer is None:
        return
    for run_id in run_ids:
        thread_id = f"{partition_id}:{conversation_id}:{run_id}"
        try:
            await checkpointer.adelete_thread(thread_id)
        except Exception as exc:
            logger.warning(
                "conversation_checkpoint_cleanup_failed",
                conversation_id=conversation_id,
                run_id=run_id,
                error=str(exc),
            )
