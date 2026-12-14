"""Knowledge base service — CRUD operations with partition-scope enforcement."""

from __future__ import annotations

import builtins

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import PartitionScope
from app.core.config import settings
from app.core.errors import (
    ForbiddenError,
    InvalidRequestError,
    KnowledgeBaseNotFoundError,
)
from app.db.models.document import Document
from app.db.models.knowledge_base import KnowledgeBase
from app.schemas.knowledge_base import (
    CreateKnowledgeBaseRequest,
    UpdateKnowledgeBaseRequest,
)


class KnowledgeBaseService:
    """Async service for knowledge base CRUD within partition scope."""

    # ── Create ──────────────────────────────────────────────────

    @staticmethod
    async def create(
        db: AsyncSession,
        scope: PartitionScope,
        data: CreateKnowledgeBaseRequest,
    ) -> KnowledgeBase:
        """Create a knowledge base in the scoped partition.

        Requires editor or owner role. Name must be unique within the partition.
        Embedding model and dimension are frozen from Settings at creation time.
        """
        if scope.role not in ("editor", "owner"):
            raise ForbiddenError("Only editors and owners can create knowledge bases.")

        # Check name uniqueness within partition
        existing = await db.scalar(
            select(KnowledgeBase).where(
                KnowledgeBase.partition_id == scope.partition_id,
                KnowledgeBase.name == data.name.strip(),
            )
        )
        if existing:
            raise InvalidRequestError(
                f"Knowledge base '{data.name}' already exists in this partition."
            )

        kb = KnowledgeBase(
            partition_id=scope.partition_id,
            name=data.name.strip(),
            description=data.description.strip() if data.description else None,
            embedding_model=settings.embedding_model,
            embedding_dimension=settings.embedding_dimension,
            created_by=scope.user_id,
        )
        db.add(kb)
        await db.flush()
        return kb

    # ── List ────────────────────────────────────────────────────

    @staticmethod
    async def list(
        db: AsyncSession,
        scope: PartitionScope,
        cursor: str | None = None,
        limit: int = 50,
    ) -> builtins.list[dict]:
        """List knowledge bases in the partition with document counts.

        Args:
            cursor: ID of the last item from the previous page (keyset pagination).
            limit: Maximum items to return.
        """
        query = select(KnowledgeBase).where(
            KnowledgeBase.partition_id == scope.partition_id,
        ).order_by(KnowledgeBase.updated_at.desc())

        if cursor:
            # Get the cursor item's updated_at for keyset pagination
            cursor_item = await db.get(KnowledgeBase, cursor)
            if cursor_item:
                query = query.where(
                    KnowledgeBase.updated_at < cursor_item.updated_at
                )

        query = query.limit(limit)

        result = await db.execute(query)
        kbs = result.scalars().all()

        items: builtins.list[dict] = []
        for kb in kbs:
            # Aggregate counts
            doc_count = await db.scalar(
                select(func.count()).where(
                    Document.knowledge_base_id == kb.id,
                )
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

            items.append({
                "id": kb.id,
                "name": kb.name,
                "description": kb.description,
                "embedding_model": kb.embedding_model,
                "embedding_dimension": kb.embedding_dimension,
                "document_count": int(doc_count),
                "ready_document_count": int(ready_doc_count),
                "chunk_count": int(chunk_count),
                "created_by": kb.created_by,
                "updated_at": kb.updated_at,
                "created_at": kb.created_at,
            })

        return items

    # ── Get ─────────────────────────────────────────────────────

    @staticmethod
    async def get(
        db: AsyncSession,
        scope: PartitionScope,
        kb_id: str,
    ) -> KnowledgeBase:
        """Get a single knowledge base, verifying partition membership."""
        kb = await db.get(KnowledgeBase, kb_id)
        if kb is None or kb.partition_id != scope.partition_id:
            raise KnowledgeBaseNotFoundError()
        return kb

    # ── Update ──────────────────────────────────────────────────

    @staticmethod
    async def update(
        db: AsyncSession,
        scope: PartitionScope,
        kb_id: str,
        data: UpdateKnowledgeBaseRequest,
    ) -> KnowledgeBase:
        """Update knowledge base metadata. Requires editor or owner role."""
        if scope.role not in ("editor", "owner"):
            raise ForbiddenError("Only editors and owners can update knowledge bases.")

        kb = await KnowledgeBaseService.get(db, scope, kb_id)

        if data.name is not None and data.name.strip() != kb.name:
            # Check name uniqueness
            existing = await db.scalar(
                select(KnowledgeBase).where(
                    KnowledgeBase.partition_id == scope.partition_id,
                    KnowledgeBase.name == data.name.strip(),
                    KnowledgeBase.id != kb_id,
                )
            )
            if existing:
                raise InvalidRequestError(
                    f"Knowledge base '{data.name}' already exists in this partition."
                )
            kb.name = data.name.strip()

        if data.description is not None:
            kb.description = data.description.strip() if data.description else None

        await db.flush()
        return kb

    # ── Delete ──────────────────────────────────────────────────

    @staticmethod
    async def validate_delete(
        db: AsyncSession,
        scope: PartitionScope,
        kb_id: str,
    ) -> None:
        """Validate an asynchronous knowledge-base deletion request."""
        if scope.role != "owner":
            raise ForbiddenError("Only owners can delete knowledge bases.")

        await KnowledgeBaseService.get(db, scope, kb_id)

    # ── Get for conversation ────────────────────────────────────

    @staticmethod
    async def get_for_conversation(
        db: AsyncSession,
        scope: PartitionScope,
        kb_ids: builtins.list[str],
    ) -> builtins.list[KnowledgeBase]:
        """Validate and return knowledge bases for use in a conversation.

        All must belong to the partition. Raises KnowledgeBaseNotFoundError if any
        is missing or does not belong to the scoped partition.
        """
        if not kb_ids:
            return []

        result = await db.execute(
            select(KnowledgeBase).where(
                KnowledgeBase.id.in_(kb_ids),
                KnowledgeBase.partition_id == scope.partition_id,
            )
        )
        kbs = list(result.scalars().all())

        found_ids = {kb.id for kb in kbs}
        for kid in kb_ids:
            if kid not in found_ids:
                raise KnowledgeBaseNotFoundError(
                    f"Knowledge base '{kid}' not found in this partition."
                )

        return kbs
