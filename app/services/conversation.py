"""Conversation service with scope enforcement and run orchestration."""

from __future__ import annotations

import builtins
from datetime import UTC, datetime

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.api.deps import PartitionScope
from app.core.config import settings
from app.core.conversation_title import DEFAULT_CONVERSATION_TITLE
from app.core.errors import (
    InvalidRequestError,
    PartitionNotFoundError,
    RunInProgressError,
)
from app.db.models.agent_run import AgentRun
from app.db.models.conversation import Conversation, ConversationKnowledgeBase
from app.db.models.document import Document
from app.db.models.knowledge_base import KnowledgeBase
from app.db.models.message import Message
from app.schemas.chat import CreateConversationRequest, UpdateConversationRequest


class ConversationService:
    """Manages conversations, messages, and agent runs within partition scope."""

    def __init__(self, db: AsyncSession):
        self.db = db

    # ── Conversation CRUD ────────────────────────────────────────

    async def create(
        self, scope: PartitionScope, data: CreateConversationRequest,
    ) -> Conversation:
        """Create a new conversation. Validates all KBs belong to partition."""

        # Validate KBs
        await self._validate_kb_ids(scope.partition_id, data.knowledge_base_ids)
        # Research can proceed with public sources even if selected KBs are empty.
        if data.retrieval_mode != "hybrid":
            for kb_id in data.knowledge_base_ids:
                count = await self.db.scalar(
                    select(func.count(Document.id)).where(
                        Document.partition_id == scope.partition_id,
                        Document.knowledge_base_id == kb_id,
                        Document.status == "ready",
                    )
                )
                if not count:
                    raise InvalidRequestError(
                        f"Knowledge base {kb_id} has no ready documents."
                    )

        # Validate retrieval mode
        mode = data.retrieval_mode or "fallback"
        if mode in ("fallback", "hybrid") and not settings.web_search_enabled:
            raise InvalidRequestError(
                "Web search is disabled. Only 'documents' mode is available."
            )

        title = (data.title or "").strip()
        conv = Conversation(
            partition_id=scope.partition_id,
            created_by=scope.user_id,
            title=title or DEFAULT_CONVERSATION_TITLE,
            title_pending=not title,
            retrieval_mode=mode,
        )
        self.db.add(conv)
        await self.db.flush()

        for kb_id in data.knowledge_base_ids:
            link = ConversationKnowledgeBase(
                conversation_id=conv.id,
                knowledge_base_id=kb_id,
            )
            self.db.add(link)

        await self.db.flush()
        return conv

    async def list(
        self, scope: PartitionScope, cursor: str | None = None, limit: int = 50,
    ) -> tuple[builtins.list[dict], int]:
        """List conversations for the current user within the partition."""
        limit = max(1, min(limit, 100))

        query = (
            select(Conversation)
            .where(
                Conversation.partition_id == scope.partition_id,
                Conversation.created_by == scope.user_id,
            )
            .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
        )

        if cursor:
            cursor_row = (await self.db.execute(
                select(Conversation.updated_at, Conversation.id).where(
                    Conversation.id == cursor,
                    Conversation.partition_id == scope.partition_id,
                    Conversation.created_by == scope.user_id,
                )
            )).one_or_none()
            if cursor_row is None:
                raise InvalidRequestError("Invalid conversation cursor.")
            query = query.where(
                or_(
                    Conversation.updated_at < cursor_row.updated_at,
                    and_(
                        Conversation.updated_at == cursor_row.updated_at,
                        Conversation.id < cursor_row.id,
                    ),
                )
            )

        query = query.limit(limit + 1)
        result = await self.db.execute(query)
        conversations = result.scalars().all()

        has_more = len(conversations) > limit
        items = conversations[:limit]

        # Enrich with KB info and message preview
        enriched = []
        for conv in items:
            kb_ids, kb_names = await self._get_conv_kb_info(conv.id)
            preview, msg_count = await self._get_message_preview(conv.id)

            enriched.append({
                "id": conv.id,
                "title": conv.title,
                "retrieval_mode": conv.retrieval_mode,
                "knowledge_base_ids": kb_ids,
                "knowledge_base_names": kb_names,
                "last_message_preview": preview,
                "message_count": msg_count,
                "created_at": conv.created_at,
                "updated_at": conv.updated_at,
            })

        return enriched, sum(1 for _ in items) + (1 if has_more else 0)

    async def get(self, scope: PartitionScope, conversation_id: str) -> Conversation:
        """Get a conversation. Only the creator can access."""
        result = await self.db.execute(
            select(Conversation).where(
                Conversation.id == conversation_id,
                Conversation.partition_id == scope.partition_id,
                Conversation.created_by == scope.user_id,
            )
        )
        conv = result.scalar_one_or_none()
        if not conv:
            raise PartitionNotFoundError()
        return conv

    async def update(
        self, scope: PartitionScope, conversation_id: str, data: UpdateConversationRequest,
    ) -> Conversation:
        """Update conversation settings."""
        conv = await self.get(scope, conversation_id)

        # Validate the final combination before changing either field. An empty
        # scope is legal only in research mode, including when changing both.
        if data.retrieval_mode is not None or data.knowledge_base_ids is not None:
            mode = data.retrieval_mode or conv.retrieval_mode
            if data.knowledge_base_ids is not None:
                kb_ids = data.knowledge_base_ids
                await self._validate_kb_ids(scope.partition_id, kb_ids)
            else:
                kb_ids, _ = await self._get_conv_kb_info(conversation_id)
            if not kb_ids and mode != "hybrid":
                raise InvalidRequestError("At least one knowledge base is required.")
            if (
                mode in ("fallback", "hybrid")
                and not settings.web_search_enabled
                and (data.retrieval_mode is not None or (mode == "hybrid" and not kb_ids))
            ):
                raise InvalidRequestError("Web search is disabled.")

        if data.title is not None:
            conv.title = data.title.strip()
            conv.title_pending = False
            # An explicit rename wins even if it repeats the previously read title.
            flag_modified(conv, "title")

        if data.retrieval_mode is not None:
            conv.retrieval_mode = data.retrieval_mode

        if data.knowledge_base_ids is not None:
            # Delete old links
            await self.db.execute(
                delete(ConversationKnowledgeBase).where(
                    ConversationKnowledgeBase.conversation_id == conversation_id,
                )
            )
            # Create new links
            for kb_id in data.knowledge_base_ids:
                link = ConversationKnowledgeBase(
                    conversation_id=conversation_id,
                    knowledge_base_id=kb_id,
                )
                self.db.add(link)

        await self.db.flush()
        return conv

    async def delete(self, scope: PartitionScope, conversation_id: str) -> builtins.list[str]:
        """Delete an idle conversation and return its run IDs for checkpoint cleanup."""
        conv = await self.get(scope, conversation_id)
        running_run_id = await self.db.scalar(
            select(AgentRun.id).where(
                AgentRun.conversation_id == conversation_id,
                AgentRun.status.in_(["queued", "running"]),
            ).limit(1)
        )
        if running_run_id:
            raise RunInProgressError(
                "Cannot delete a conversation while a run is in progress."
            )
        run_ids = list((await self.db.scalars(
            select(AgentRun.id).where(AgentRun.conversation_id == conversation_id)
        )).all())
        # Agent runs also reference their user/assistant messages without ON DELETE
        # actions. Remove them first so the conversation's message cascade can run.
        await self.db.execute(
            delete(AgentRun).where(AgentRun.conversation_id == conversation_id)
        )
        await self.db.delete(conv)
        await self.db.flush()
        return run_ids

    # ── Messages ─────────────────────────────────────────────────

    async def get_messages(
        self, scope: PartitionScope, conversation_id: str,
        cursor: str | None = None, limit: int = 50, direction: str = "after",
    ) -> builtins.list[dict]:
        """Get messages for a conversation. Only creator can access."""
        await self.get(scope, conversation_id)  # verify access

        reading_backwards = direction in {"latest", "before"}
        if direction == "before" and not cursor:
            raise InvalidRequestError("A before page requires a message cursor.")
        # Several regeneration attempts may share one question. Join only the
        # latest run so history, counts and cursors still operate on messages.
        latest_run = (
            select(AgentRun.id).where(
                AgentRun.conversation_id == conversation_id,
                AgentRun.partition_id == scope.partition_id,
                AgentRun.requested_by == scope.user_id,
                or_(AgentRun.assistant_message_id == Message.id,
                    AgentRun.user_message_id == Message.id),
            ).order_by(AgentRun.created_at.desc(), AgentRun.id.desc()).limit(1).scalar_subquery()
        )
        query = (
            select(Message, latest_run)
            .where(
                Message.conversation_id == conversation_id,
                Message.partition_id == scope.partition_id,
            )
        )
        if reading_backwards:
            query = query.order_by(Message.created_at.desc(), Message.id.desc())
        else:
            query = query.order_by(Message.created_at.asc(), Message.id.asc())

        if cursor:
            cursor_row = (await self.db.execute(
                select(Message.created_at, Message.id).where(
                    Message.id == cursor,
                    Message.conversation_id == conversation_id,
                    Message.partition_id == scope.partition_id,
                )
            )).one_or_none()
            if cursor_row is None:
                raise InvalidRequestError("Invalid message cursor.")
            if reading_backwards:
                position = or_(Message.created_at < cursor_row.created_at, and_(
                    Message.created_at == cursor_row.created_at, Message.id < cursor_row.id,
                ))
            else:
                position = or_(Message.created_at > cursor_row.created_at, and_(
                    Message.created_at == cursor_row.created_at, Message.id > cursor_row.id,
                ))
            query = query.where(position)

        query = query.limit(max(1, min(limit, 100)))
        result = await self.db.execute(query)
        messages = list(result.all())
        if reading_backwards:
            messages.reverse()

        return [
            {
                "id": m.id,
                "role": m.role,
                "content": m.content,
                "citations": m.citations_json or [],
                "reasoning_content": m.reasoning_content,
                "run_id": run_id,
                "supplement": (m.trace_json or {}).get("supplement"),
                "evidence_path": (m.trace_json or {}).get("evidence_path"),
                "fact_checks": (m.trace_json or {}).get("fact_checks", []),
                "document_ids": (m.trace_json or {}).get("document_ids", []),
                "created_at": m.created_at,
            }
            for m, run_id in messages
        ]

    async def get_recent_messages(
        self, scope: PartitionScope, conversation_id: str, n: int = 20,
    ) -> builtins.list[dict]:
        """Get last N messages (user+assistant turns) for context."""
        await self.get(scope, conversation_id)

        result = await self.db.execute(
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                Message.partition_id == scope.partition_id,
            )
            .order_by(Message.created_at.desc())
            .limit(n)
        )
        return [
            {"role": m.role, "content": m.content}
            for m in reversed(list(result.scalars().all()))
        ]

    # ── Agent Runs ───────────────────────────────────────────────

    async def check_idempotent(
        self, scope: PartitionScope, client_request_id: str,
    ) -> AgentRun | None:
        """Check if a run with the same client_request_id already exists."""
        result = await self.db.execute(
            select(AgentRun).where(
                AgentRun.partition_id == scope.partition_id,
                AgentRun.requested_by == scope.user_id,
                AgentRun.client_request_id == client_request_id,
            )
        )
        return result.scalar_one_or_none()

    async def check_running(self, conversation_id: str) -> bool:
        """Check if there's already a running/queued run for this conversation."""
        result = await self.db.execute(
            select(func.count(AgentRun.id)).where(
                AgentRun.conversation_id == conversation_id,
                AgentRun.status.in_(["queued", "running"]),
            )
        )
        count = result.scalar() or 0
        return count > 0

    async def create_user_message(
        self, scope: PartitionScope, conversation_id: str, content: str,
    ) -> Message:
        """Create a user message record."""
        msg = Message(
            partition_id=scope.partition_id,
            conversation_id=conversation_id,
            author_user_id=scope.user_id,
            role="user",
            content=content,
        )
        self.db.add(msg)
        await self.db.flush()
        return msg

    async def create_run(
        self,
        scope: PartitionScope,
        conversation_id: str,
        user_message_id: str,
        client_request_id: str,
        knowledge_base_ids: builtins.list[str],
        retrieval_mode: str,
    ) -> AgentRun:
        """Create a queued agent run."""
        run = AgentRun(
            partition_id=scope.partition_id,
            conversation_id=conversation_id,
            requested_by=scope.user_id,
            client_request_id=client_request_id,
            user_message_id=user_message_id,
            knowledge_base_ids_json=knowledge_base_ids,
            retrieval_mode=retrieval_mode,
            status="queued",
        )
        self.db.add(run)
        await self.db.flush()
        return run

    async def update_run_status(
        self, run_id: str, status: str, **kwargs,
    ) -> None:
        """Update run status and optional fields."""
        values = {"status": status, **kwargs}
        if status == "running" and "started_at" not in kwargs:
            values["started_at"] = datetime.now(UTC)
        if status in ("completed", "failed", "cancelled"):
            values["finished_at"] = datetime.now(UTC)

        await self.db.execute(
            update(AgentRun).where(AgentRun.id == run_id).values(**values)
        )
        await self.db.flush()

    async def create_assistant_message(
        self,
        scope: PartitionScope,
        conversation_id: str,
        content: str,
        citations: builtins.list[dict] | None = None,
        trace: dict | None = None,
    ) -> Message:
        """Create an assistant message record."""
        msg = Message(
            partition_id=scope.partition_id,
            conversation_id=conversation_id,
            author_user_id=None,  # assistant messages have no author
            role="assistant",
            content=content,
            citations_json=citations or [],
            trace_json=trace,
        )
        self.db.add(msg)
        await self.db.flush()
        return msg

    async def get_run(self, scope: PartitionScope, run_id: str) -> dict | None:
        """Get a run by ID within partition scope."""
        result = await self.db.execute(
            select(AgentRun).where(
                AgentRun.id == run_id,
                AgentRun.partition_id == scope.partition_id,
                AgentRun.requested_by == scope.user_id,
            )
        )
        run = result.scalar_one_or_none()
        if not run:
            return None

        return {
            "id": run.id,
            "status": run.status,
            "conversation_id": run.conversation_id,
            "user_message_id": run.user_message_id,
            "assistant_message_id": run.assistant_message_id,
            "knowledge_base_ids": run.knowledge_base_ids_json,
            "retrieval_mode": run.retrieval_mode,
            "trace": ({
                k: v for k, v in run.trace_json.items()
                if k in {
                    "steps", "evidence_path", "document_ids", "supplement", "retry_from_run_id",
                }
            } if run.trace_json else None),
            "can_retry_evidence": bool(
                run.status in {"failed", "cancelled"}
                and (run.trace_json or {}).get("retry_evidence")
            ),
            "error_code": run.error_code,
            "started_at": run.started_at,
            "finished_at": run.finished_at,
        }

    async def cancel_run(self, scope: PartitionScope, run_id: str) -> str:
        """Cancel a run. Returns current status after operation."""
        allowed = (
            AgentRun.id == run_id, AgentRun.partition_id == scope.partition_id,
            AgentRun.requested_by == scope.user_id,
        )
        await self.db.execute(update(AgentRun).where(
            *allowed, AgentRun.status.in_(("queued", "running")),
        ).values(status="cancelled", finished_at=datetime.now(UTC)))
        state = await self.db.scalar(select(AgentRun.status).where(*allowed))
        if state is None:
            raise PartitionNotFoundError()
        if state != "cancelled":
            raise InvalidRequestError("Cannot cancel a completed or failed run.")
        from app.agent.supplement_state import SupplementStateService

        await SupplementStateService().release_by_consumer_run(self.db, consumer_run_id=run_id)
        return state

    # ── Dashboard ────────────────────────────────────────────────

    async def get_dashboard(self, scope: PartitionScope) -> dict:
        """Get partition dashboard metrics."""
        # KB count
        kb_count = await self.db.scalar(
            select(func.count(KnowledgeBase.id)).where(
                KnowledgeBase.partition_id == scope.partition_id,
            )
        ) or 0

        # Document stats
        doc_count = await self.db.scalar(
            select(func.count(Document.id)).where(
                Document.partition_id == scope.partition_id,
            )
        ) or 0

        ready_count = await self.db.scalar(
            select(func.count(Document.id)).where(
                Document.partition_id == scope.partition_id,
                Document.status == "ready",
            )
        ) or 0

        chunk_sum = await self.db.scalar(
            select(func.sum(Document.chunk_count)).where(
                Document.partition_id == scope.partition_id,
            )
        ) or 0

        storage_sum = await self.db.scalar(
            select(func.sum(Document.size_bytes)).where(
                Document.partition_id == scope.partition_id,
            )
        ) or 0

        # Member count
        from app.db.models.partition_member import PartitionMember
        member_count = await self.db.scalar(
            select(func.count(PartitionMember.user_id)).where(
                PartitionMember.partition_id == scope.partition_id,
            )
        ) or 0

        return {
            "knowledge_base_count": kb_count,
            "document_count": doc_count,
            "ready_document_count": ready_count,
            "chunk_count": chunk_sum,
            "month_question_count": 0,  # Would need message query
            "storage_bytes": storage_sum,
            "member_count": member_count,
        }

    # ── Helpers ──────────────────────────────────────────────────

    async def _validate_kb_ids(
        self, partition_id: str, kb_ids: builtins.list[str]
    ) -> None:
        """Verify all KB IDs belong to the partition."""
        if not kb_ids:
            return
        result = await self.db.execute(
            select(func.count(KnowledgeBase.id)).where(
                KnowledgeBase.id.in_(kb_ids),
                KnowledgeBase.partition_id == partition_id,
            )
        )
        found = result.scalar() or 0
        if found != len(kb_ids):
            raise InvalidRequestError("One or more knowledge bases do not exist in this partition.")

    async def _get_conv_kb_info(
        self, conversation_id: str
    ) -> tuple[builtins.list[str], builtins.list[str]]:
        """Get KB IDs and names for a conversation."""
        result = await self.db.execute(
            select(ConversationKnowledgeBase).where(
                ConversationKnowledgeBase.conversation_id == conversation_id,
            )
        )
        links = result.scalars().all()
        kb_ids = [link.knowledge_base_id for link in links]

        kb_names = []
        if kb_ids:
            kb_result = await self.db.execute(
                select(KnowledgeBase.name).where(KnowledgeBase.id.in_(kb_ids))
            )
            kb_names = list(kb_result.scalars().all())

        return kb_ids, kb_names

    async def _get_message_preview(self, conversation_id: str) -> tuple[str | None, int]:
        """Get last message preview and total count."""
        count = await self.db.scalar(
            select(func.count(Message.id)).where(
                Message.conversation_id == conversation_id,
            )
        ) or 0

        result = await self.db.execute(
            select(Message.content)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.desc())
            .limit(1)
        )
        last = result.scalar_one_or_none()
        preview = last[:80] + "…" if last and len(last) > 80 else last
        return preview, count
