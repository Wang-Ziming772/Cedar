"""Document API endpoints."""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, File, Query, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    PartitionScope,
    get_partition_scope,
    require_editor,
)
from app.db.session import get_db
from app.schemas.document import (
    ContentResponse,
    DocumentResponse,
    DocumentUploadResponse,
)
from app.services.document import DocumentService

router = APIRouter(tags=["documents"])


# ── Upload ─────────────────────────────────────────────────────

@router.post(
    "/partitions/{partition_id}/knowledge-bases/{kb_id}/documents",
    response_model=DocumentUploadResponse,
    status_code=202,
)
async def upload_document(
    partition_id: str,
    kb_id: str,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    scope: PartitionScope = Depends(require_editor),
    db: AsyncSession = Depends(get_db),
) -> DocumentUploadResponse:
    """Upload a document to a knowledge base. Requires editor or owner role.

    The document is ingested asynchronously. Check document status to know
    when ingestion is complete.
    """
    result = await DocumentService.upload(
        db, scope, kb_id, file, background_tasks,
    )
    return DocumentUploadResponse(**result)


# ── List ───────────────────────────────────────────────────────

@router.get(
    "/partitions/{partition_id}/knowledge-bases/{kb_id}/documents",
    response_model=list[DocumentResponse],
)
async def list_documents_in_kb(
    partition_id: str,
    kb_id: str,
    status: str | None = Query(default=None, description="Filter by document status"),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> list[DocumentResponse]:
    """List documents in a specific knowledge base. Any member can view."""
    items = await DocumentService.list(
        db, scope, kb_id=kb_id, status=status, cursor=cursor, limit=limit,
    )
    return [DocumentResponse(**item) for item in items]


@router.get(
    "/partitions/{partition_id}/documents",
    response_model=list[DocumentResponse],
)
async def search_documents(
    partition_id: str,
    q: str | None = Query(default=None, description="Search query (Phase 3: semantic search)"),
    kb_id: str | None = Query(default=None, description="Filter by knowledge base"),
    status: str | None = Query(default=None, description="Filter by status"),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> list[DocumentResponse]:
    """List/search documents across the partition. Any member can view.

    Currently supports status/kb filtering. Semantic search will be added in Phase 3.
    """
    items = await DocumentService.list(
        db, scope, q=q, kb_id=kb_id, status=status, cursor=cursor, limit=limit,
    )
    return [DocumentResponse(**item) for item in items]


# ── Get ────────────────────────────────────────────────────────

@router.get(
    "/partitions/{partition_id}/documents/{document_id}",
    response_model=DocumentResponse,
)
async def get_document(
    partition_id: str,
    document_id: str,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> DocumentResponse:
    """Get a document by ID. Any member can view."""
    item = await DocumentService.get(db, scope, document_id)
    return DocumentResponse(**item)


@router.get(
    "/partitions/{partition_id}/documents/{document_id}/content",
    response_model=ContentResponse,
)
async def get_document_content(
    partition_id: str,
    document_id: str,
    chunk_id: str | None = Query(default=None, description="Specific chunk to retrieve"),
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> ContentResponse:
    """Get indexed content and a provable frozen location when one is available."""
    result = await DocumentService.get_content(db, scope, document_id, chunk_id)
    return ContentResponse(**result)


# ── Reindex ────────────────────────────────────────────────────

@router.post(
    "/partitions/{partition_id}/documents/{document_id}/reindex",
    status_code=202,
)
async def reindex_document(
    partition_id: str,
    document_id: str,
    background_tasks: BackgroundTasks,
    scope: PartitionScope = Depends(require_editor),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Trigger reindexing of a document. Requires editor or owner role."""
    await DocumentService.reindex(db, scope, document_id, background_tasks)
    return {"status": "accepted"}


# ── Delete ─────────────────────────────────────────────────────

@router.delete(
    "/partitions/{partition_id}/documents/{document_id}",
    status_code=202,
)
async def delete_document(
    partition_id: str,
    document_id: str,
    background_tasks: BackgroundTasks,
    scope: PartitionScope = Depends(require_editor),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete a document. Requires editor or owner role."""
    await DocumentService.delete(db, scope, document_id, background_tasks)
    return {"status": "accepted"}
