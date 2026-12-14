"""Chat and conversation API endpoints (§13.9-13.10)."""

from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.file_scope import checked_files
from app.agent.runtime import get_agent_service, notify_cancel
from app.api.deps import (
    PartitionScope,
    get_partition_scope,
)
from app.core.config import settings
from app.core.errors import (
    InvalidRequestError,
    PartitionNotFoundError,
)
from app.db.session import get_db
from app.schemas.chat import (
    ConversationResponse,
    CreateConversationRequest,
    MessageResponse,
    NonStreamingResponse,
    RunResponse,
    SendMessageRequest,
    UpdateConversationRequest,
)
from app.services.conversation import ConversationService
from app.verification.policy import check_legacy_outbound, legacy_egress

router = APIRouter(tags=["chat"])


async def _effective_retrieval_scope(
    service: ConversationService,
    scope: PartitionScope,
    conversation_id: str,
    conversation_mode: str,
    body: SendMessageRequest,
) -> tuple[list[str], str]:
    """Resolve per-message overrides without widening the saved scope."""
    kb_ids = body.knowledge_base_ids
    if kb_ids is None:
        kb_ids, _ = await service._get_conv_kb_info(conversation_id)
    mode = body.retrieval_mode or conversation_mode
    if not kb_ids:
        if mode != "hybrid":
            raise InvalidRequestError("At least one knowledge base is required.")
        if not settings.web_search_enabled:
            raise InvalidRequestError("Web search is disabled. Only 'documents' mode is available.")
    await service._validate_kb_ids(scope.partition_id, kb_ids)
    if body.document_ids is not None:
        await checked_files(service.db, scope.partition_id, kb_ids, body.document_ids)
    return kb_ids, mode


# ── Conversations ────────────────────────────────────────────────

@router.post(
    "/partitions/{partition_id}/conversations",
    response_model=ConversationResponse,
    status_code=201,
)
async def create_conversation(
    partition_id: str,
    body: CreateConversationRequest,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> ConversationResponse:
    """Create a new conversation."""
    service = ConversationService(db)
    conv = await service.create(scope, body)
    kb_ids, kb_names = await service._get_conv_kb_info(conv.id)
    return ConversationResponse(
        id=conv.id,
        title=conv.title,
        retrieval_mode=conv.retrieval_mode,
        knowledge_base_ids=kb_ids,
        knowledge_base_names=kb_names,
        last_message_preview=None,
        message_count=0,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
    )


@router.get(
    "/partitions/{partition_id}/conversations",
    response_model=list[ConversationResponse],
)
async def list_conversations(
    partition_id: str,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
) -> list[ConversationResponse]:
    """List user's conversations in the partition."""
    service = ConversationService(db)
    items, _ = await service.list(scope, cursor, limit)
    return [ConversationResponse(**item) for item in items]


@router.get(
    "/partitions/{partition_id}/conversations/{conversation_id}/messages",
    response_model=list[MessageResponse],
)
async def get_messages(
    partition_id: str,
    conversation_id: str,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    direction: Literal["after", "latest", "before"] = Query(default="after"),
) -> list[MessageResponse]:
    """Get messages for a conversation."""
    service = ConversationService(db)
    messages = await service.get_messages(scope, conversation_id, cursor, limit, direction)
    return [MessageResponse(**m) for m in messages]


@router.get("/partitions/{partition_id}/conversations/{conversation_id}",
            response_model=ConversationResponse)
async def get_conversation(
    partition_id: str, conversation_id: str, scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> ConversationResponse:
    service = ConversationService(db)
    conv = await service.get(scope, conversation_id)
    kb_ids, kb_names = await service._get_conv_kb_info(conversation_id)
    preview, count = await service._get_message_preview(conversation_id)
    return ConversationResponse(
        id=conv.id, title=conv.title, retrieval_mode=conv.retrieval_mode,
        knowledge_base_ids=kb_ids, knowledge_base_names=kb_names, last_message_preview=preview,
        message_count=count, created_at=conv.created_at, updated_at=conv.updated_at,
    )


@router.patch(
    "/partitions/{partition_id}/conversations/{conversation_id}",
    response_model=ConversationResponse,
)
async def update_conversation(
    partition_id: str,
    conversation_id: str,
    body: UpdateConversationRequest,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> ConversationResponse:
    """Update conversation settings."""
    service = ConversationService(db)
    conv = await service.update(scope, conversation_id, body)
    kb_ids, kb_names = await service._get_conv_kb_info(conv.id)
    preview, msg_count = await service._get_message_preview(conv.id)
    return ConversationResponse(
        id=conv.id,
        title=conv.title,
        retrieval_mode=conv.retrieval_mode,
        knowledge_base_ids=kb_ids,
        knowledge_base_names=kb_names,
        last_message_preview=preview,
        message_count=msg_count,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
    )


@router.delete("/partitions/{partition_id}/conversations/{conversation_id}", status_code=200)
async def delete_conversation(
    partition_id: str,
    conversation_id: str,
    background_tasks: BackgroundTasks,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete a conversation."""
    service = ConversationService(db)
    run_ids = await service.delete(scope, conversation_id)
    from app.agent.runtime import delete_conversation_checkpoints

    background_tasks.add_task(
        delete_conversation_checkpoints,
        partition_id,
        conversation_id,
        run_ids,
    )
    return {"status": "ok"}


# ── Messages (Non-streaming) ────────────────────────────────────

@router.post(
    "/partitions/{partition_id}/conversations/{conversation_id}/messages",
    response_model=NonStreamingResponse,
    dependencies=[Depends(legacy_egress)],
)
async def send_message(
    partition_id: str,
    conversation_id: str,
    body: SendMessageRequest,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Send a message and get a non-streaming response."""
    service = ConversationService(db)
    conv = await service.get(scope, conversation_id)

    kb_ids, mode = await _effective_retrieval_scope(
        service, scope, conversation_id, conv.retrieval_mode, body,
    )
    await check_legacy_outbound("model")
    result = await get_agent_service().run(
        partition_id=scope.partition_id,
        user_id=scope.user_id,
        conversation_id=conversation_id,
        user_message=body.content,
        document_ids=body.document_ids,
        knowledge_base_ids=kb_ids,
        retrieval_mode=mode,
        client_request_id=body.client_request_id,
        response_language=body.response_language,
        reasoning_effort=body.reasoning_effort,
        allow_supplement=body.allow_supplement,
        continuation_of_run_id=body.continuation_of_run_id,
        retry_from_run_id=body.retry_from_run_id,
    )

    run_data = await service.get_run(scope, result["run_id"])
    if not run_data or not run_data["assistant_message_id"]:
        raise RuntimeError("Agent run completed without an assistant message.")
    from sqlalchemy import select

    from app.db.models.message import Message
    msg = (await db.execute(
        select(Message).where(Message.id == run_data["assistant_message_id"])
    )).scalar_one()
    return {
        "run_id": result["run_id"], "message_id": msg.id,
        "partition_id": scope.partition_id, "conversation_id": conversation_id,
        "content": msg.content, "citations": msg.citations_json or [],
        "fact_checks": (msg.trace_json or {}).get("fact_checks", []),
        "evidence_path": (msg.trace_json or {}).get("evidence_path"),
        "reasoning_content": msg.reasoning_content,
        "trace": run_data["trace"] or {}, "created_at": msg.created_at,
    }


# ── SSE Streaming ────────────────────────────────────────────────

@router.post(
    "/partitions/{partition_id}/conversations/{conversation_id}/messages/stream",
    dependencies=[Depends(legacy_egress)],
)
async def send_message_stream(
    partition_id: str,
    conversation_id: str,
    body: SendMessageRequest,
    request: Request,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Send a message and stream the agent response via SSE."""
    service = ConversationService(db)
    conv = await service.get(scope, conversation_id)

    kb_ids, mode = await _effective_retrieval_scope(
        service, scope, conversation_id, conv.retrieval_mode, body,
    )
    await check_legacy_outbound("model")
    agent = get_agent_service()

    async def event_generator():
        async for event in agent.run_stream(
            partition_id=scope.partition_id,
            user_id=scope.user_id,
            conversation_id=conversation_id,
            user_message=body.content,
            document_ids=body.document_ids,
            knowledge_base_ids=kb_ids,
            retrieval_mode=mode,
            client_request_id=body.client_request_id,
            response_language=body.response_language,
            reasoning_effort=body.reasoning_effort,
            allow_supplement=body.allow_supplement,
            continuation_of_run_id=body.continuation_of_run_id,
            retry_from_run_id=body.retry_from_run_id,
        ):
            if await request.is_disconnected():
                return
            yield event

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


# ── Agent Runs ───────────────────────────────────────────────────

@router.get(
    "/partitions/{partition_id}/runs/{run_id}",
    response_model=RunResponse,
)
async def get_run(
    partition_id: str,
    run_id: str,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> RunResponse:
    """Get agent run status."""
    service = ConversationService(db)
    run_data = await service.get_run(scope, run_id)
    if not run_data:
        raise PartitionNotFoundError()
    return RunResponse(**run_data)


@router.post("/partitions/{partition_id}/runs/{run_id}/cancel", status_code=202)
async def cancel_run(
    partition_id: str,
    run_id: str,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Cancel a running agent run."""
    service = ConversationService(db)
    new_status = await service.cancel_run(scope, run_id)
    await db.commit()
    notify_cancel(run_id)
    return {"status": new_status, "run_id": run_id}


# ── SSE Helpers ──────────────────────────────────────────────────

def _sse_event(event: str, data: dict) -> str:
    """Format an SSE event string."""
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"
