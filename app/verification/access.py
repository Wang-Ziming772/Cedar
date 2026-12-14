"""Live membership, source access, and outbound policy for verification."""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ForbiddenError
from app.db.models.partition import Partition
from app.db.models.partition_member import PartitionMember
from app.db.models.user import User
from app.verification.contracts import (
    Outbound,
    OutboundForbidden,
    VerificationNotFound,
    web_host,
)


async def require_member(
    db: AsyncSession, partition_id: str, user_id: str, *, write: bool = False
) -> str:
    role = await db.scalar(
        select(PartitionMember.role)
        .join(Partition, Partition.id == PartitionMember.partition_id)
        .join(User, User.id == PartitionMember.user_id)
        .where(
            Partition.id == partition_id,
            Partition.status == "active",
            User.id == user_id,
            User.status == "active",
        )
    )
    if role not in ("owner", "editor", "viewer"):
        raise VerificationNotFound()
    if write and role == "viewer":
        raise ForbiddenError()
    return role


async def resolve_sources(
    db: AsyncSession,
    partition_id: str,
    version_ids: Iterable[str],
    *,
    user_id: str,
) -> list:
    from app.verification.sources import resolve_version

    versions = []
    for version_id in sorted(set(version_ids)):
        try:
            version = await resolve_version(db, partition_id, version_id, user_id=user_id)
        except AppError as exc:
            if exc.status_code not in (403, 404, 410):
                raise
            raise VerificationNotFound() from exc
        if version is None:
            raise VerificationNotFound()
        versions.append(version)
    return versions


def selected_versions(inputs: dict) -> tuple[str, ...]:
    if inputs.get("task_type") == "paper_comparison":
        return tuple(inputs["paper_source_version_ids"])
    return (inputs["old_source_version_id"], inputs["new_source_version_id"])


async def live_policy(db: AsyncSession, partition_id: str) -> dict:
    from app.verification.policy import effective_policy

    return await effective_policy(db, partition_id)


def effective_domains(inputs: dict, policy: dict) -> list[str]:
    web = inputs["web_policy"]
    frozen = inputs["partition_policy"]
    if not frozen.get("allow_web") or not policy.get("allow_web"):
        return []
    domains = set(web["allowed_domains"])
    domains.update(web_host(url) for url in web["official_urls"])
    for version in (frozen, policy):
        if allowed := version.get("allowed_domains"):
            domains = {
                domain
                for domain in domains
                if any(domain == owner or domain.endswith("." + owner) for owner in allowed)
            }
    return sorted(domains)


def authorize_outbound(
    inputs: dict,
    policy: dict,
    versions: list,
    outbound: Outbound,
    web_target: str | None = None,
    web_origin: str | None = None,
) -> None:
    frozen = inputs["partition_policy"]
    if outbound == "model":
        if (
            not inputs["allow_cloud"]
            or not frozen.get("allow_cloud")
            or not policy.get("allow_cloud")
        ):
            raise OutboundForbidden()
        for candidate in (frozen, policy):
            allowed = candidate.get("allowed_knowledge_base_ids")
            if allowed is not None and any(
                version.knowledge_base_id is not None and version.knowledge_base_id not in allowed
                for version in versions
            ):
                raise OutboundForbidden()
        return
    web = inputs["web_policy"]
    domains = effective_domains(inputs, policy)
    if outbound == "web_search":
        if not (web["allow_search"] and web["public_terms"] and domains):
            raise OutboundForbidden()
        if web_target and web_target not in domains:
            raise OutboundForbidden()
        return
    if web_target is None or web_host(web_target) not in domains:
        raise OutboundForbidden()
    if (web_origin or web_target) not in web["official_urls"] and not web["allow_search"]:
        raise OutboundForbidden()
    if web_origin and web_host(web_origin) not in domains:
        raise OutboundForbidden()
