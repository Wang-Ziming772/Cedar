"""Partition service with scope enforcement."""

from __future__ import annotations

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.errors import (
    ForbiddenError,
    LastPartitionOwnerError,
    PartitionNotFoundError,
)
from app.db.base import utcnow
from app.db.models.agent_run import AgentRun
from app.db.models.partition import Partition
from app.db.models.partition_member import PartitionMember
from app.db.models.user import User


async def create_partition(
    db: AsyncSession,
    name: str,
    slug: str,
    description: str | None,
    created_by: str,
) -> Partition:
    """Create a new partition. Creator becomes owner."""
    partition = Partition(
        name=name.strip(),
        slug=slug.strip().lower(),
        description=description.strip() if description else None,
        created_by=created_by,
    )
    db.add(partition)
    await db.flush()

    # Add creator as owner
    member = PartitionMember(
        partition_id=partition.id,
        user_id=created_by,
        role="owner",
    )
    db.add(member)
    await db.flush()

    return partition


async def get_partition(
    db: AsyncSession,
    partition_id: str,
    user_id: str,
) -> Partition | None:
    """Get a partition if user is a member."""
    result = await db.execute(
        select(Partition)
        .join(PartitionMember, PartitionMember.partition_id == Partition.id)
        .where(
            Partition.id == partition_id,
            PartitionMember.user_id == user_id,
            Partition.status == "active",
        )
    )
    return result.scalar_one_or_none()


async def list_user_partitions(
    db: AsyncSession,
    user_id: str,
) -> list[dict]:
    """List partitions the user is a member of."""
    result = await db.execute(
        select(PartitionMember)
        .options(selectinload(PartitionMember.partition))
        .where(PartitionMember.user_id == user_id)
    )
    memberships = result.scalars().all()

    partitions = []
    for m in memberships:
        p = m.partition
        if p.status != "active":
            continue

        # Count members
        member_count = await db.scalar(
            select(func.count()).where(
                PartitionMember.partition_id == p.id
            )
        )

        # Count knowledge bases
        from app.db.models.knowledge_base import KnowledgeBase
        kb_count = await db.scalar(
            select(func.count()).where(
                KnowledgeBase.partition_id == p.id
            )
        )

        # Count documents
        from app.db.models.document import Document
        doc_count = await db.scalar(
            select(func.count()).where(
                Document.partition_id == p.id
            )
        )

        partitions.append({
            "id": p.id,
            "name": p.name,
            "slug": p.slug,
            "description": p.description,
            "status": p.status,
            "role": m.role,
            "member_count": member_count or 0,
            "knowledge_base_count": kb_count or 0,
            "document_count": doc_count or 0,
            "updated_at": p.updated_at,
            "created_at": p.created_at,
        })

    return partitions


async def get_partition_detail(
    db: AsyncSession,
    partition_id: str,
    user_id: str,
) -> dict | None:
    partitions = await list_user_partitions(db, user_id)
    for p in partitions:
        if p["id"] == partition_id:
            return p
    return None


async def update_partition(
    db: AsyncSession,
    partition_id: str,
    user_id: str,
    name: str | None,
    description: str | None,
) -> Partition:
    """Update partition metadata. Requires owner."""
    member = await _get_owner_member(db, partition_id, user_id)

    partition = member.partition
    if name is not None:
        partition.name = name.strip()
    if description is not None:
        partition.description = description.strip()

    await db.flush()
    return partition


async def delete_partition(
    db: AsyncSession,
    partition_id: str,
    user_id: str,
) -> None:
    """Mark partition as deleting. Only owner can trigger."""
    member = await _get_owner_member(db, partition_id, user_id)

    partition = member.partition
    partition.status = "deleting"
    await db.execute(update(AgentRun)
        .where(
            AgentRun.partition_id == partition_id,
            AgentRun.status.in_(["queued", "running"]),
        )
        .values(status="cancelled", error_code="PARTITION_DELETED", finished_at=utcnow()))
    from app.jobs.queue import enqueue_job
    from app.jobs.runtime import notify_job_worker

    await enqueue_job(
        db, job_type="partition_delete", target_id=partition_id, partition_id=partition_id,
    )
    await db.commit()
    notify_job_worker()


async def list_members(
    db: AsyncSession,
    partition_id: str,
    user_id: str,
) -> list[dict]:
    """List partition members. Any member can view."""
    # Verify membership
    result = await db.execute(
        select(PartitionMember)
        .where(
            PartitionMember.partition_id == partition_id,
            PartitionMember.user_id == user_id,
        )
    )
    if not result.scalar_one_or_none():
        raise PartitionNotFoundError()

    # Fetch all members with user info
    result = await db.execute(
        select(PartitionMember)
        .options(selectinload(PartitionMember.user))
        .where(PartitionMember.partition_id == partition_id)
    )
    memberships = result.scalars().all()

    members = []
    for m in memberships:
        u = m.user
        members.append({
            "user_id": u.id,
            "username": u.username,
            "display_name": u.display_name,
            "role": m.role,
            "last_seen_at": None,  # Could query from auth_sessions
            "is_current_user": u.id == user_id,
        })

    return members


async def add_member(
    db: AsyncSession,
    partition_id: str,
    actor_user_id: str,
    username: str,
    role: str,
) -> dict:
    """Add a member to a partition. Requires owner."""
    await _get_owner_member(db, partition_id, actor_user_id)

    # Find target user
    result = await db.execute(
        select(User).where(User.username == username.strip().lower())
    )
    target_user = result.scalar_one_or_none()
    if not target_user:
        from app.core.errors import InvalidRequestError
        raise InvalidRequestError("User not found.")

    # Check existing membership
    result = await db.execute(
        select(PartitionMember).where(
            PartitionMember.partition_id == partition_id,
            PartitionMember.user_id == target_user.id,
        )
    )
    if result.scalar_one_or_none():
        from app.core.errors import InvalidRequestError
        raise InvalidRequestError("User is already a member.")

    member = PartitionMember(
        partition_id=partition_id,
        user_id=target_user.id,
        role=role,
    )
    db.add(member)
    await db.flush()

    return {
        "user_id": target_user.id,
        "username": target_user.username,
        "display_name": target_user.display_name,
        "role": role,
        "is_current_user": target_user.id == actor_user_id,
    }


async def update_member_role(
    db: AsyncSession,
    partition_id: str,
    actor_user_id: str,
    target_user_id: str,
    new_role: str,
) -> dict:
    """Update a member's role. Requires owner."""
    await _get_owner_member(db, partition_id, actor_user_id)

    result = await db.execute(
        select(PartitionMember)
        .options(selectinload(PartitionMember.user))
        .where(
            PartitionMember.partition_id == partition_id,
            PartitionMember.user_id == target_user_id,
        )
    )
    member = result.scalar_one_or_none()
    if not member:
        raise PartitionNotFoundError()

    # Prevent downgrading the last owner
    if member.role == "owner" and new_role != "owner":
        owner_count = await db.scalar(
            select(func.count()).where(
                PartitionMember.partition_id == partition_id,
                PartitionMember.role == "owner",
            )
        )
        if owner_count and owner_count <= 1:
            raise LastPartitionOwnerError()

    member.role = new_role
    await db.flush()

    return {
        "user_id": member.user.id,
        "username": member.user.username,
        "display_name": member.user.display_name,
        "role": new_role,
        "is_current_user": target_user_id == actor_user_id,
    }


async def remove_member(
    db: AsyncSession,
    partition_id: str,
    actor_user_id: str,
    target_user_id: str,
) -> None:
    """Remove a member from a partition. Requires owner."""
    await _get_owner_member(db, partition_id, actor_user_id)

    result = await db.execute(
        select(PartitionMember).where(
            PartitionMember.partition_id == partition_id,
            PartitionMember.user_id == target_user_id,
        )
    )
    member = result.scalar_one_or_none()
    if not member:
        raise PartitionNotFoundError()

    # Prevent removing the last owner
    if member.role == "owner":
        owner_count = await db.scalar(
            select(func.count()).where(
                PartitionMember.partition_id == partition_id,
                PartitionMember.role == "owner",
            )
        )
        if owner_count and owner_count <= 1:
            raise LastPartitionOwnerError()

    await db.delete(member)
    await db.flush()


async def _get_owner_member(
    db: AsyncSession,
    partition_id: str,
    user_id: str,
) -> PartitionMember:
    """Get member with owner role, raising if not found."""
    result = await db.execute(
        select(PartitionMember)
        .options(selectinload(PartitionMember.partition))
        .where(
            PartitionMember.partition_id == partition_id,
            PartitionMember.user_id == user_id,
            PartitionMember.role == "owner",
        )
    )
    member = result.scalar_one_or_none()
    if not member:
        # Check if they're even a member
        result = await db.execute(
            select(PartitionMember).where(
                PartitionMember.partition_id == partition_id,
                PartitionMember.user_id == user_id,
            )
        )
        if result.scalar_one_or_none():
            raise ForbiddenError()
        raise PartitionNotFoundError()
    if member.partition.status != "active":
        raise PartitionNotFoundError()
    return member
