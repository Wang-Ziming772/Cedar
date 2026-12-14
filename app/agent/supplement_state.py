"""Transactional lifecycle for cross-turn model-knowledge supplementation."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.file_scope import blocked_history
from app.db.models.agent_run import AgentRun
from app.db.models.message import Message


class SupplementStateService:
    """Use the source AgentRun as truth and mirror state to its assistant message."""

    async def load_latest_pending(
        self,
        db: AsyncSession,
        *,
        partition_id: str,
        conversation_id: str,
        knowledge_base_ids: list[str] | None = None,
        selected: list[str] | None = None,
    ) -> dict[str, Any] | None:
        source_run = await db.scalar(
            select(AgentRun)
            .where(
                AgentRun.partition_id == partition_id,
                AgentRun.conversation_id == conversation_id,
                AgentRun.trace_json.is_not(None),
                AgentRun.trace_json["supplement"]["status"].as_string().in_(
                    ["required", "reserved", "consumed", "superseded"]
                ),
            )
            .order_by(AgentRun.created_at.desc(), AgentRun.id.desc())
            .limit(1)
        )
        supplement = self._supplement_from_run(source_run)
        if source_run is None or supplement is None:
            return None
        if supplement.get("status") != "required":
            # The newest lifecycle record is a barrier. Older requests must not
            # reappear after this one has been reserved or finished.
            return None
        source_message = (
            await db.get(Message, source_run.assistant_message_id)
            if source_run.assistant_message_id
            else None
        )
        if knowledge_base_ids is not None and (
            not set(source_run.knowledge_base_ids_json or []) <= set(knowledge_base_ids)
            or (source_message and await blocked_history(
                db, partition_id, [source_message], knowledge_base_ids, selected or []
            ))
        ):
            return None
        return {
            "supplement": supplement,
            "answer": source_message.content if source_message else "",
            "citations": list(source_message.citations_json or [])
            if source_message
            else [],
            "retrieval_mode": source_run.retrieval_mode,
            "document_ids": (source_run.trace_json or {}).get("document_ids", []),
        }

    async def reserve(
        self,
        db: AsyncSession,
        *,
        pending: dict[str, Any],
        reserved_by_run_id: str,
    ) -> dict[str, Any] | None:
        source_run = await db.get(AgentRun, str(pending.get("source_run_id") or ""))
        current = self._supplement_from_run(source_run)
        if source_run is None or current is None or current.get("status") != "required":
            return None
        reserved = deepcopy(current)
        reserved["status"] = "reserved"
        reserved["reserved_by_run_id"] = reserved_by_run_id
        if not await self._conditional_write(
            db,
            source_run=source_run,
            expected_status="required",
            replacement=reserved,
        ):
            return None
        return reserved

    async def consume(
        self,
        db: AsyncSession,
        *,
        reservation: dict[str, Any],
        consumed_by_run_id: str,
    ) -> bool:
        source_run = await db.get(
            AgentRun, str(reservation.get("source_run_id") or "")
        )
        current = self._supplement_from_run(source_run)
        if (
            source_run is None
            or current is None
            or current.get("status") != "reserved"
            or current.get("reserved_by_run_id") != consumed_by_run_id
        ):
            return False
        consumed = deepcopy(current)
        consumed["status"] = "consumed"
        consumed["consumed_by_run_id"] = consumed_by_run_id
        return await self._conditional_write(
            db,
            source_run=source_run,
            expected_status="reserved",
            expected_consumer_run_id=consumed_by_run_id,
            replacement=consumed,
        )

    async def supersede(
        self,
        db: AsyncSession,
        *,
        pending: dict[str, Any],
        superseded_by_run_id: str,
    ) -> bool:
        source_run = await db.get(AgentRun, str(pending.get("source_run_id") or ""))
        current = self._supplement_from_run(source_run)
        if source_run is None or current is None or current.get("status") != "required":
            return False
        superseded = deepcopy(current)
        superseded["status"] = "superseded"
        superseded["superseded_by_run_id"] = superseded_by_run_id
        return await self._conditional_write(
            db,
            source_run=source_run,
            expected_status="required",
            replacement=superseded,
        )

    async def release_by_consumer_run(
        self,
        db: AsyncSession,
        *,
        consumer_run_id: str,
    ) -> bool:
        source_run = await self._find_reserved_source(db, consumer_run_id)
        current = self._supplement_from_run(source_run)
        if source_run is None or current is None:
            return False
        required = deepcopy(current)
        required["status"] = "required"
        required.pop("reserved_by_run_id", None)
        required.pop("consumed_by_run_id", None)
        return await self._conditional_write(
            db,
            source_run=source_run,
            expected_status="reserved",
            expected_consumer_run_id=consumer_run_id,
            replacement=required,
        )

    async def _find_reserved_source(
        self,
        db: AsyncSession,
        consumer_run_id: str,
    ) -> AgentRun | None:
        return await db.scalar(
            select(AgentRun)
            .where(
                AgentRun.trace_json["supplement"]["status"].as_string()
                == "reserved",
                AgentRun.trace_json["supplement"]["reserved_by_run_id"].as_string()
                == consumer_run_id,
            )
            .limit(1)
        )

    async def _conditional_write(
        self,
        db: AsyncSession,
        *,
        source_run: AgentRun,
        expected_status: str,
        replacement: dict[str, Any],
        expected_consumer_run_id: str | None = None,
    ) -> bool:
        trace = deepcopy(source_run.trace_json or {})
        trace["supplement"] = replacement
        conditions = [
            AgentRun.id == source_run.id,
            AgentRun.trace_json["supplement"]["status"].as_string()
            == expected_status,
        ]
        if expected_consumer_run_id is not None:
            conditions.append(
                AgentRun.trace_json["supplement"]["reserved_by_run_id"].as_string()
                == expected_consumer_run_id
            )
        result = cast(
            CursorResult[Any],
            await db.execute(
                update(AgentRun).where(*conditions).values(trace_json=trace)
            ),
        )
        if result.rowcount != 1:
            return False
        if source_run.assistant_message_id:
            source_message = await db.get(Message, source_run.assistant_message_id)
            if source_message is not None:
                message_trace = deepcopy(source_message.trace_json or {})
                message_trace["supplement"] = replacement
                await db.execute(
                    update(Message)
                    .where(Message.id == source_message.id)
                    .values(trace_json=message_trace)
                )
        return True

    @staticmethod
    def _supplement_from_run(source_run: AgentRun | None) -> dict[str, Any] | None:
        if source_run is None or not isinstance(source_run.trace_json, dict):
            return None
        supplement = source_run.trace_json.get("supplement")
        if not isinstance(supplement, dict):
            return None
        return deepcopy(supplement)
