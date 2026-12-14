"""Dashboard and search API endpoints."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    PartitionScope,
    get_partition_scope,
)
from app.db.models.agent_run import AgentRun
from app.db.models.conversation import Conversation
from app.db.models.document import Document
from app.db.models.knowledge_base import KnowledgeBase
from app.db.models.partition_member import PartitionMember
from app.db.session import get_db
from app.schemas.chat import DashboardResponse, SearchResultItem

router = APIRouter(tags=["dashboard"])


@router.get(
    "/partitions/{partition_id}/dashboard",
    response_model=DashboardResponse,
)
async def get_dashboard(
    partition_id: str,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Return aggregate statistics for the partition dashboard."""

    # Knowledge base count
    kb_count = await db.scalar(
        select(func.count()).where(
            KnowledgeBase.partition_id == scope.partition_id,
        )
    ) or 0

    # Document counts
    doc_count = await db.scalar(
        select(func.count()).where(
            Document.partition_id == scope.partition_id,
        )
    ) or 0

    ready_doc_count = await db.scalar(
        select(func.count()).where(
            Document.partition_id == scope.partition_id,
            Document.status == "ready",
        )
    ) or 0

    # Total chunk count
    chunk_count = await db.scalar(
        select(func.sum(Document.chunk_count)).where(
            Document.partition_id == scope.partition_id,
        )
    ) or 0

    # Total storage bytes
    storage_bytes = await db.scalar(
        select(func.sum(Document.size_bytes)).where(
            Document.partition_id == scope.partition_id,
        )
    ) or 0

    # Member count
    member_count = await db.scalar(
        select(func.count()).where(
            PartitionMember.partition_id == scope.partition_id,
        )
    ) or 0

    now = datetime.now(UTC)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_question_count = await db.scalar(
        select(func.count()).where(
            AgentRun.partition_id == scope.partition_id,
            AgentRun.created_at >= month_start,
        )
    ) or 0

    return {
        "knowledge_base_count": int(kb_count),
        "document_count": int(doc_count),
        "ready_document_count": int(ready_doc_count),
        "chunk_count": int(chunk_count),
        "month_question_count": month_question_count,
        "storage_bytes": int(storage_bytes),
        "member_count": int(member_count),
    }


@router.get(
    "/partitions/{partition_id}/search",
    response_model=list[SearchResultItem],
)
async def search_partition(
    partition_id: str,
    q: str = Query(..., min_length=2, description="Search query"),
    types: str = Query(
        default="document,knowledge_base,conversation",
        description="Comma-separated types to search: document,knowledge_base,conversation",
    ),
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """Search within the partition across documents, knowledge bases, and conversations.

    Returns a list of search results with type, id, title, subtitle, and updated_at.
    This endpoint performs metadata search; document content retrieval remains
    available through the RAG workflow.
    """
    requested_types = {item.strip().lower() for item in types.split(",") if item.strip()}
    results: list[dict] = []

    search_pattern = f"%{q}%"

    # Search knowledge bases
    if "knowledge_base" in requested_types:
        kb_result = await db.execute(
            select(KnowledgeBase).where(
                KnowledgeBase.partition_id == scope.partition_id,
                func.lower(KnowledgeBase.name).like(func.lower(search_pattern)),
            ).order_by(KnowledgeBase.updated_at.desc()).limit(10)
        )
        for kb in kb_result.scalars().all():
            results.append({
                "type": "knowledge_base",
                "id": kb.id,
                "title": kb.name,
                "subtitle": kb.description or "",
                "updated_at": kb.updated_at,
            })

    # Search documents
    if "document" in requested_types:
        doc_result = await db.execute(
            select(Document).where(
                Document.partition_id == scope.partition_id,
                func.lower(Document.original_name).like(func.lower(search_pattern)),
            ).order_by(Document.updated_at.desc()).limit(10)
        )
        for doc in doc_result.scalars().all():
            results.append({
                "type": "document",
                "id": doc.id,
                "title": doc.original_name,
                "subtitle": f"Status: {doc.status} | {doc.size_bytes:,} bytes",
                "updated_at": doc.updated_at,
            })

    if "conversation" in requested_types:
        conversation_result = await db.execute(
            select(Conversation)
            .where(
                Conversation.partition_id == scope.partition_id,
                Conversation.created_by == scope.user_id,
                func.lower(Conversation.title).like(func.lower(search_pattern)),
            )
            .order_by(Conversation.updated_at.desc())
            .limit(10)
        )
        for conversation in conversation_result.scalars().all():
            results.append({
                "type": "conversation",
                "id": conversation.id,
                "title": conversation.title,
                "subtitle": f"Mode: {conversation.retrieval_mode}",
                "updated_at": conversation.updated_at,
            })

    return results
