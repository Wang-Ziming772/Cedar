"""Transactional storage and presentation for verification runs."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import InvalidRequestError
from app.db.base import ensure_utc, utcnow
from app.db.models.verification import ArtifactRevision, VerificationEvent, VerificationRun
from app.verification.access import live_policy, require_member, resolve_sources, selected_versions
from app.verification.contracts import (
    BUDGET_LIMITS,
    EXECUTOR_VERSION,
    TERMINAL_STATES,
    IdempotencyConflict,
    PaperComparisonCreate,
    RunCreate,
    Scope,
    VerificationNotFound,
    WebPolicy,
)


async def begin_write(db: AsyncSession) -> None:
    # Take SQLite's writer lock before reading any state used to make a write decision.
    await db.execute(text("BEGIN IMMEDIATE"))


def json_digest(value: dict) -> str:
    normalized = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(normalized.encode()).hexdigest()


def timestamp(value: datetime | None) -> str | None:
    return ensure_utc(value).isoformat() if value else None


def run_snapshot(run: VerificationRun) -> dict:
    path = f"/#/verification/{run.partition_id}/{run.id}"
    artifact = (
        {"id": run.artifact_id, "revision": run.artifact_revision} if run.artifact_id else None
    )
    return {
        "id": run.id,
        "url": path,
        "status": run.status,
        "inputs": {
            key: value
            for key, value in run.inputs.items()
            if key
            not in ("partition_policy", "request_base", "source_builds", "source_generations")
        },
        "progress": run.progress,
        "budget": run.budget,
        "quality": run.quality,
        "stop_reason": run.stop_reason,
        "error_code": run.error_code,
        "last_event_id": run.event_sequence,
        "artifact": artifact,
        "created_at": timestamp(run.created_at),
        "updated_at": timestamp(run.updated_at),
        "started_at": timestamp(run.started_at),
        "finished_at": timestamp(run.finished_at),
    }


def append_event(db: AsyncSession, run: VerificationRun, kind: str, **payload: object) -> None:
    run.event_sequence += 1
    run.updated_at = utcnow()
    db.add(
        VerificationEvent(
            run_id=run.id,
            sequence=run.event_sequence,
            kind=kind,
            payload=payload,
        )
    )


async def _authorize_run_sources(db: AsyncSession, run: VerificationRun) -> None:
    version_ids = set(selected_versions(run.inputs))
    revision_ref = None
    if run.artifact_id and run.artifact_revision:
        revision_ref = (run.artifact_id, run.artifact_revision)
    elif parent := run.inputs.get("parent_revision"):
        revision_ref = (parent["artifact_id"], parent["revision"])
    if revision_ref is not None:
        revision = await db.get(ArtifactRevision, revision_ref)
        if revision is None:
            raise VerificationNotFound()
        version_ids.update(revision.source_version_ids)
    await resolve_sources(db, run.partition_id, version_ids, user_id=run.created_by)


async def get_private_run(
    db: AsyncSession, partition_id: str, user_id: str, run_id: str
) -> VerificationRun:
    await require_member(db, partition_id, user_id)
    run = await db.get(VerificationRun, run_id)
    if run is None or run.partition_id != partition_id or run.created_by != user_id:
        raise VerificationNotFound()
    await _authorize_run_sources(db, run)
    return run


async def list_private_runs(
    db: AsyncSession, partition_id: str, user_id: str, *, limit: int = 50, before: str | None = None
) -> list[dict]:
    await require_member(db, partition_id, user_id)
    query = select(VerificationRun).where(
        VerificationRun.partition_id == partition_id, VerificationRun.created_by == user_id
    )
    if before:
        boundary = await get_private_run(db, partition_id, user_id, before)
        query = query.where(
            or_(
                VerificationRun.created_at < boundary.created_at,
                (VerificationRun.created_at == boundary.created_at)
                & (VerificationRun.id < boundary.id),
            )
        )
    snapshots: list[dict] = []
    # Read more pages if recently revoked sources hide entries in the requested range.
    offset = 0
    while len(snapshots) < limit:
        records = list(
            (
                await db.scalars(
                    query.order_by(VerificationRun.created_at.desc(), VerificationRun.id.desc())
                    .limit(limit)
                    .offset(offset)
                )
            ).all()
        )
        for run in records:
            try:
                await _authorize_run_sources(db, run)
            except VerificationNotFound:
                continue
            snapshots.append(run_snapshot(run))
            if len(snapshots) == limit:
                break
        if len(records) < limit:
            break
        offset += len(records)
    return snapshots


async def create_run(
    db: AsyncSession, partition_id: str, user_id: str, request: RunCreate | PaperComparisonCreate
) -> VerificationRun:
    from app.verification.artifacts import get_private_revision

    await begin_write(db)
    await require_member(db, partition_id, user_id, write=True)
    operation = "derive" if request.parent_revision else "compare"
    body = request.model_dump(mode="json", exclude={"client_request_id"})
    papers = isinstance(request, PaperComparisonCreate)
    existing = await db.scalar(
        select(VerificationRun).where(
            VerificationRun.partition_id == partition_id,
            VerificationRun.created_by == user_id,
            VerificationRun.operation == operation,
            VerificationRun.client_request_id == request.client_request_id,
        )
    )
    if existing is not None:
        await _authorize_run_sources(db, existing)
        if json_digest(_normalize_inputs(body, existing.inputs.get("request_base", {}))) != (
            existing.request_hash
        ):
            raise IdempotencyConflict()
        return existing

    inherited = {}
    prior_run = None
    if request.parent_revision:
        _, parent = await get_private_revision(
            db,
            partition_id,
            user_id,
            request.parent_revision.artifact_id,
            request.parent_revision.revision,
        )
        prior_run = await db.get(VerificationRun, parent.run_id)
        if prior_run is None:
            raise VerificationNotFound()
        if papers != (prior_run.inputs.get("task_type") == "paper_comparison"):
            raise InvalidRequestError("复查必须使用原报告的任务类型。")
        common = ("goal", "web_policy", "allow_cloud")
        specific = ("paper_source_version_ids", "metrics") if papers else (
            "old_source_version_id", "new_source_version_id", "as_of", "scope",
        )
        inherited = {key: prior_run.inputs[key] for key in common + specific}
        if papers:
            if any(
                body.get(key) not in (None, inherited[key])
                for key in ("goal", "paper_source_version_ids", "metrics", "web_policy")
            ):
                raise InvalidRequestError("论文复查沿用原目标、指标与来源。更改范围请新建对比。")
        else:
            for role in ("old", "new"):
                key = f"{role}_source_version_id"
                if body[key] in (None, inherited[key]):
                    inherited[f"{role}_label"] = prior_run.inputs[f"{role}_label"]
        if not set(body["row_ids"]).issubset({row["id"] for row in parent.report["rows"]}):
            raise InvalidRequestError("所选复查条目不在父修订中。")
    elif request.row_ids:
        raise InvalidRequestError("复查条目需要父修订。")

    normalized = _normalize_inputs(body, inherited)
    if papers:
        if not normalized.get("paper_source_version_ids") or not normalized.get("goal"):
            raise InvalidRequestError("请选择 2 至 5 篇论文并填写对比目标。")
    elif not all(
        normalized.get(key) for key in ("old_source_version_id", "new_source_version_id", "goal")
    ):
        raise InvalidRequestError("请选择旧版和新版来源，并填写核验目标。")
    elif normalized["old_source_version_id"] == normalized["new_source_version_id"]:
        raise InvalidRequestError("旧版和新版必须是不同的来源版本。")
    web = normalized["web_policy"]
    if web["allow_search"] and not (
        web["public_terms"] and (web["allowed_domains"] or web["official_urls"])
    ):
        raise InvalidRequestError("启用官网搜索时须填写公开搜索词和允许的域名。")

    versions = {
        source.id: source
        for source in await resolve_sources(
            db,
            partition_id,
            selected_versions(normalized),
            user_id=user_id,
        )
    }
    if papers and not prior_run:
        if any(v.kind == "web" and v.mime_type != "application/pdf" for v in versions.values()):
            raise InvalidRequestError("公开论文来源须为可读取的 PDF。网页可作为独立扩展阅读。")
        if len({v.sha256 for v in versions.values()}) != len(versions):
            raise InvalidRequestError("所选论文中有内容完全相同的文件，请保留一份。")
    frozen_inputs = {
        **normalized,
        "request_base": inherited,
        "partition_policy": await live_policy(db, partition_id),
        "source_builds": {item.id: item.active_build_id for item in versions.values()},
        "source_generations": {item.id: item.active_generation_id for item in versions.values()},
    }
    if papers:
        if prior_run is not None:
            # Rechecking even one row keeps the exact parse and index for every other cell.
            for key in ("source_builds", "source_generations"):
                frozen_inputs[key] = prior_run.inputs[key]
    else:
        for role in ("old", "new"):
            version = versions[normalized[f"{role}_source_version_id"]]
            frozen_inputs[f"{role}_label"] = frozen_inputs[f"{role}_label"] or version.label
    run = VerificationRun(
        partition_id=partition_id,
        created_by=user_id,
        operation=operation,
        client_request_id=request.client_request_id,
        request_hash=json_digest(normalized),
        inputs=frozen_inputs,
        executor_version=EXECUTOR_VERSION,
        status="queued",
        progress={"stage": "queued", "completed": 0, "total": None},
        budget={
            "limits": dict(BUDGET_LIMITS),
            "used": dict.fromkeys(BUDGET_LIMITS, 0),
            "unknown_external_calls": 0,
        },
    )
    db.add(run)
    await db.flush()
    append_event(db, run, "queued", progress=run.progress)
    await db.flush()
    return run


def _normalize_inputs(body: dict, inherited: dict) -> dict:
    normalized = {
        key: value if value is not None else inherited.get(key) for key, value in body.items()
    }
    if normalized.get("task_type") == "paper_comparison":
        normalized["metrics"] = list(dict.fromkeys(normalized.get("metrics") or []))
    else:
        normalized["scope"] = normalized["scope"] or Scope().model_dump()
    normalized["web_policy"] = normalized["web_policy"] or WebPolicy().model_dump()
    normalized["allow_cloud"] = bool(normalized["allow_cloud"])
    return normalized


def account_runtime(run: VerificationRun, now: datetime) -> None:
    if run.accounted_at is None:
        return
    end = min(now, ensure_utc(run.lease_expires_at)) if run.lease_expires_at else now
    elapsed = max(0, (end - ensure_utc(run.accounted_at)).total_seconds())
    used = run.budget["used"]
    run.budget = {
        **run.budget,
        "used": {**used, "active_seconds": used["active_seconds"] + elapsed},
    }
    run.accounted_at = end


def finish_run(
    db: AsyncSession,
    run: VerificationRun,
    state: str,
    *,
    reason: str,
    error_code: str | None = None,
) -> None:
    now = utcnow()
    account_runtime(run, now)
    run.status = state
    run.stop_reason = reason
    run.error_code = error_code
    run.finished_at = now
    run.lease_expires_at = None
    run.accounted_at = None
    artifact = (
        {"id": run.artifact_id, "revision": run.artifact_revision} if run.artifact_id else None
    )
    append_event(
        db,
        run,
        state,
        status=state,
        stop_reason=reason,
        error_code=error_code,
        artifact=artifact,
        progress=run.progress,
        quality=run.quality,
    )


async def cancel_run(
    db: AsyncSession, partition_id: str, user_id: str, run_id: str
) -> VerificationRun:
    await begin_write(db)
    run = await get_private_run(db, partition_id, user_id, run_id)
    if run.status not in TERMINAL_STATES:
        await mark_interrupted_model_steps(db, run)
        finish_run(db, run, "cancelled", reason="user_cancelled")
        await db.flush()
    return run


async def mark_interrupted_model_steps(db: AsyncSession, run: VerificationRun) -> None:
    from app.db.models.verification import VerificationStep

    steps = list(
        (
            await db.scalars(
                select(VerificationStep).where(
                    VerificationStep.run_id == run.id,
                    VerificationStep.outbound == "model",
                    VerificationStep.status == "reserved",
                )
            )
        ).all()
    )
    for step in steps:
        step.status = "unknown"
    if steps:
        run.budget = {
            **run.budget,
            "unknown_external_calls": run.budget["unknown_external_calls"] + len(steps),
        }
        append_event(db, run, "progress", progress=run.progress, external_call_unknown=True)
