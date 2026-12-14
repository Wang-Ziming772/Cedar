"""Partition and member API endpoints (§13.4)."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    CurrentUser,
    PartitionScope,
    get_current_user,
    get_partition_scope,
    require_owner,
)
from app.db.session import get_db
from app.schemas.partition import (
    AddMemberRequest,
    MemberResponse,
    PartitionCreate,
    PartitionResponse,
    PartitionUpdate,
    UpdateMemberRequest,
)
from app.services import partition as partition_service

router = APIRouter(tags=["partitions"])


@router.post("/partitions", response_model=PartitionResponse, status_code=201)
async def create_partition(
    body: PartitionCreate,
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PartitionResponse:
    """Create a new knowledge partition. Creator becomes owner."""
    partition = await partition_service.create_partition(
        db, body.name, body.slug, body.description, current_user.id,
    )
    return PartitionResponse(
        id=partition.id,
        name=partition.name,
        slug=partition.slug,
        description=partition.description,
        status=partition.status,
        role="owner",
        member_count=1,
        knowledge_base_count=0,
        document_count=0,
        updated_at=partition.updated_at,
        created_at=partition.created_at,
    )


@router.get("/partitions", response_model=list[PartitionResponse])
async def list_partitions(
    current_user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[PartitionResponse]:
    """List partitions the current user is a member of."""
    partitions = await partition_service.list_user_partitions(db, current_user.id)
    return [PartitionResponse(**p) for p in partitions]


@router.get("/partitions/{partition_id}", response_model=PartitionResponse)
async def get_partition(
    partition_id: str,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> PartitionResponse:
    """Get partition details."""
    detail = await partition_service.get_partition_detail(db, partition_id, scope.user_id)
    if not detail:
        from app.core.errors import PartitionNotFoundError
        raise PartitionNotFoundError()
    return PartitionResponse(**detail)


@router.patch("/partitions/{partition_id}", response_model=PartitionResponse)
async def update_partition(
    partition_id: str,
    body: PartitionUpdate,
    scope: PartitionScope = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> PartitionResponse:
    """Update partition metadata. Owner only."""
    partition = await partition_service.update_partition(
        db, partition_id, scope.user_id, body.name, body.description,
    )
    return PartitionResponse(
        id=partition.id,
        name=partition.name,
        slug=partition.slug,
        description=partition.description,
        status=partition.status,
        role=scope.role,
        member_count=0,
        knowledge_base_count=0,
        document_count=0,
        updated_at=partition.updated_at,
        created_at=partition.created_at,
    )


@router.delete("/partitions/{partition_id}", status_code=202)
async def delete_partition(
    partition_id: str,
    scope: PartitionScope = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Mark partition as deleting. Owner only."""
    await partition_service.delete_partition(db, partition_id, scope.user_id)
    return {"status": "accepted"}


# ── Members ──────────────────────────────────────────────────────

@router.get(
    "/partitions/{partition_id}/members",
    response_model=list[MemberResponse],
)
async def list_members(
    partition_id: str,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> list[MemberResponse]:
    """List partition members. Any member can view."""
    members = await partition_service.list_members(db, partition_id, scope.user_id)
    return [MemberResponse(**m) for m in members]


@router.post(
    "/partitions/{partition_id}/members",
    response_model=MemberResponse,
    status_code=201,
)
async def add_member(
    partition_id: str,
    body: AddMemberRequest,
    scope: PartitionScope = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> MemberResponse:
    """Add a member to the partition. Owner only."""
    member = await partition_service.add_member(
        db, partition_id, scope.user_id, body.username, body.role,
    )
    return MemberResponse(**member)


@router.patch(
    "/partitions/{partition_id}/members/{user_id}",
    response_model=MemberResponse,
)
async def update_member(
    partition_id: str,
    user_id: str,
    body: UpdateMemberRequest,
    scope: PartitionScope = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> MemberResponse:
    """Update a member's role. Owner only."""
    member = await partition_service.update_member_role(
        db, partition_id, scope.user_id, user_id, body.role,
    )
    return MemberResponse(**member)


@router.delete("/partitions/{partition_id}/members/{user_id}", status_code=200)
async def remove_member(
    partition_id: str,
    user_id: str,
    scope: PartitionScope = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Remove a member from the partition. Owner only."""
    await partition_service.remove_member(db, partition_id, scope.user_id, user_id)
    return {"status": "ok"}
