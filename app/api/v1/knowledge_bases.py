"""Knowledge base API endpoints — mounted under /partitions/{partition_id}/knowledge-bases."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    PartitionScope,
    get_partition_scope,
    require_editor,
    require_owner,
)
from app.db.session import get_db
from app.schemas.knowledge_base import (
    CreateKnowledgeBaseRequest,
    KnowledgeBaseResponse,
    UpdateKnowledgeBaseRequest,
)
from app.services.knowledge_base import KnowledgeBaseService

router = APIRouter(tags=["knowledge-bases"])


@router.post("", response_model=KnowledgeBaseResponse, status_code=201)
async def create_knowledge_base(
    body: CreateKnowledgeBaseRequest,
    scope: PartitionScope = Depends(require_editor),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeBaseResponse:
    """Create a new knowledge base. Requires editor or owner role."""
    kb = await KnowledgeBaseService.create(db, scope, body)

    return KnowledgeBaseResponse(
        id=kb.id,
        name=kb.name,
        description=kb.description,
        embedding_model=kb.embedding_model,
        embedding_dimension=kb.embedding_dimension,
        document_count=0,
        ready_document_count=0,
        chunk_count=0,
        created_by=kb.created_by,
        updated_at=kb.updated_at,
        created_at=kb.created_at,
    )


@router.get("", response_model=list[KnowledgeBaseResponse])
async def list_knowledge_bases(
    cursor: str | None = Query(default=None, description="Cursor for keyset pagination"),
    limit: int = Query(default=50, ge=1, le=200),
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> list[KnowledgeBaseResponse]:
    """List knowledge bases in the partition. Any member can view."""
    items = await KnowledgeBaseService.list(db, scope, cursor=cursor, limit=limit)
    return [KnowledgeBaseResponse(**item) for item in items]


@router.get("/{kb_id}", response_model=KnowledgeBaseResponse)
async def get_knowledge_base(
    kb_id: str,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeBaseResponse:
    """Get a knowledge base by ID. Any member can view."""
    kb = await KnowledgeBaseService.get(db, scope, kb_id)

    from sqlalchemy import func, select

    from app.db.models.document import Document

    doc_count = await db.scalar(
        select(func.count()).where(Document.knowledge_base_id == kb.id)
    ) or 0
    ready_doc_count = await db.scalar(
        select(func.count()).where(
            Document.knowledge_base_id == kb.id,
            Document.status == "ready",
        )
    ) or 0
    chunk_count = await db.scalar(
        select(func.sum(Document.chunk_count)).where(
            Document.knowledge_base_id == kb.id,
        )
    ) or 0

    return KnowledgeBaseResponse(
        id=kb.id,
        name=kb.name,
        description=kb.description,
        embedding_model=kb.embedding_model,
        embedding_dimension=kb.embedding_dimension,
        document_count=int(doc_count),
        ready_document_count=int(ready_doc_count),
        chunk_count=int(chunk_count),
        created_by=kb.created_by,
        updated_at=kb.updated_at,
        created_at=kb.created_at,
    )


@router.patch("/{kb_id}", response_model=KnowledgeBaseResponse)
async def update_knowledge_base(
    kb_id: str,
    body: UpdateKnowledgeBaseRequest,
    scope: PartitionScope = Depends(require_editor),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeBaseResponse:
    """Update knowledge base metadata. Requires editor or owner role."""
    kb = await KnowledgeBaseService.update(db, scope, kb_id, body)

    from sqlalchemy import func, select

    from app.db.models.document import Document

    doc_count = await db.scalar(
        select(func.count()).where(Document.knowledge_base_id == kb.id)
    ) or 0
    ready_doc_count = await db.scalar(
        select(func.count()).where(
            Document.knowledge_base_id == kb.id,
            Document.status == "ready",
        )
    ) or 0
    chunk_count = await db.scalar(
        select(func.sum(Document.chunk_count)).where(
            Document.knowledge_base_id == kb.id,
        )
    ) or 0

    return KnowledgeBaseResponse(
        id=kb.id,
        name=kb.name,
        description=kb.description,
        embedding_model=kb.embedding_model,
        embedding_dimension=kb.embedding_dimension,
        document_count=int(doc_count),
        ready_document_count=int(ready_doc_count),
        chunk_count=int(chunk_count),
        created_by=kb.created_by,
        updated_at=kb.updated_at,
        created_at=kb.created_at,
    )


@router.delete("/{kb_id}", status_code=200)
async def delete_knowledge_base(
    kb_id: str,
    scope: PartitionScope = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete a knowledge base and all its documents. Requires owner role."""
    await KnowledgeBaseService.validate_delete(db, scope, kb_id)
    from app.ingestion.service import IngestionService

    await IngestionService.delete_knowledge_base(
        partition_id=scope.partition_id,
        kb_id=kb_id,
    )
    return {"status": "deleted"}
