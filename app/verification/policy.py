"""Partition-level limits shared by verification and the existing chat entry points."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextvars import ContextVar
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import JSON, ForeignKey, String, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from app.api.deps import PartitionScope, get_partition_scope, require_owner
from app.core.config import settings
from app.core.errors import ForbiddenError, InvalidRequestError
from app.core.security import compute_token_digest
from app.db.base import Base, utcnow
from app.db.models.agent_run import AgentRun
from app.db.models.auth_session import AuthSession
from app.db.models.conversation import ConversationKnowledgeBase
from app.db.models.knowledge_base import KnowledgeBase
from app.db.models.partition import Partition
from app.db.models.partition_member import PartitionMember
from app.db.models.user import User
from app.db.session import get_db


class PartitionEgressPolicy(Base):
    __tablename__ = "partition_egress_policies"
    partition_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("partitions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    policy: Mapped[dict] = mapped_column(JSON, nullable=False)


class EgressPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allow_cloud: bool = True
    allow_web: bool = True
    allowed_domains: list[str] = Field(default_factory=list, max_length=100)
    allowed_knowledge_base_ids: list[str] | None = Field(default=None, max_length=500)

    @field_validator("allowed_domains")
    @classmethod
    def normalize_domains(cls, domains: list[str]) -> list[str]:
        import re

        clean = []
        for raw in domains:
            host = raw.strip().rstrip(".").encode("idna").decode().lower()
            if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host):
                raise ValueError("Expected a public DNS domain.")
            clean.append(host)
        return sorted(set(clean))


async def effective_policy(db: AsyncSession, partition_id: str) -> dict[str, Any]:
    stored = await db.scalar(
        select(PartitionEgressPolicy.policy).where(
            PartitionEgressPolicy.partition_id == partition_id,
        )
    )
    return EgressPolicy.model_validate(stored or {}).model_dump()


router = APIRouter(prefix="/partitions/{partition_id}", tags=["verification-policy"])


@router.get("/verification-policy", response_model=EgressPolicy)
async def read_policy(
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await effective_policy(db, scope.partition_id)


@router.put("/verification-policy", response_model=EgressPolicy)
async def save_policy(
    body: EgressPolicy,
    scope: PartitionScope = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> EgressPolicy:
    ids = set(body.allowed_knowledge_base_ids or [])
    if ids:
        found = await db.scalars(
            select(KnowledgeBase.id).where(
                KnowledgeBase.partition_id == scope.partition_id,
                KnowledgeBase.id.in_(ids),
            )
        )
        if set(found) != ids:
            raise InvalidRequestError("Unknown knowledge base in this partition.")
    stmt = insert(PartitionEgressPolicy).values(
        partition_id=scope.partition_id, policy=body.model_dump()
    )
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=["partition_id"],
            set_={"policy": stmt.excluded.policy},
        )
    )
    return body


_chat_scope: ContextVar[tuple | None] = ContextVar("cedar_chat_egress", default=None)
_chat_run: ContextVar[str | None] = ContextVar("cedar_chat_run", default=None)


def bind_legacy_run(run_id: str) -> None:
    if _chat_scope.get() is not None:
        _chat_run.set(run_id)


async def legacy_egress(
    request: Request,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> AsyncIterator[None]:
    session_factory = async_sessionmaker(db.bind)
    conversation_id = request.path_params.get("conversation_id")
    cookie = request.cookies.get(settings.auth_session_cookie_name)
    digest = compute_token_digest(cookie) if cookie else None
    token = _chat_scope.set((session_factory, scope, conversation_id, digest))
    run_token = _chat_run.set(None)
    try:
        yield
    finally:
        _chat_run.reset(run_token)
        _chat_scope.reset(token)


async def check_legacy_outbound(kind: str) -> None:
    guard = _chat_scope.get()
    if guard is None:
        return
    sessions, scope, conversation_id, digest = guard
    async with sessions() as db:
        if digest and not await db.scalar(select(AuthSession.id).where(
            AuthSession.token_digest == digest, AuthSession.user_id == scope.user_id,
            AuthSession.revoked_at.is_(None), AuthSession.expires_at > utcnow(),
        )):
            raise ForbiddenError("The requesting session is no longer active.")
        if run_id := _chat_run.get():
            state = await db.scalar(select(AgentRun.status).where(
                AgentRun.id == run_id, AgentRun.requested_by == scope.user_id,
            ))
            if state not in ("queued", "running", "completed"):
                raise ForbiddenError("The chat run is no longer available.")
        member = await db.scalar(
            select(PartitionMember.role)
            .join(
                Partition,
                Partition.id == PartitionMember.partition_id,
            )
            .join(User, User.id == PartitionMember.user_id)
            .where(
                PartitionMember.partition_id == scope.partition_id,
                PartitionMember.user_id == scope.user_id,
                Partition.status == "active",
                User.status == "active",
            )
        )
        if not member:
            raise ForbiddenError("Access to the partition has been revoked.")
        policy = await effective_policy(db, scope.partition_id)
        if kind == "web":
            if not policy["allow_web"] or policy["allowed_domains"]:
                raise ForbiddenError("This partition requires scoped website verification.")
            if conversation_id and policy["allowed_knowledge_base_ids"] is not None:
                raise ForbiddenError("This conversation requires restricted research sources.")
            return
        if not policy["allow_cloud"]:
            raise ForbiddenError("Cloud processing is disabled for this partition.")
        allowed = policy["allowed_knowledge_base_ids"]
        if allowed is not None and conversation_id:
            scope_ids = set(
                await db.scalars(
                    select(ConversationKnowledgeBase.knowledge_base_id).where(
                        ConversationKnowledgeBase.conversation_id == conversation_id,
                    )
                )
            )
            history = await db.scalars(
                select(AgentRun.knowledge_base_ids_json).where(
                    AgentRun.partition_id == scope.partition_id,
                    AgentRun.conversation_id == conversation_id,
                )
            )
            for ids in history:
                scope_ids.update(ids or [])
            if not scope_ids or not scope_ids.issubset(allowed):
                raise ForbiddenError("Conversation history includes cloud-restricted sources.")
