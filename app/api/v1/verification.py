"""Private verification runs, event replay, revision editing, and fixed exports."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import PartitionScope, get_partition_scope, require_editor
from app.core.config import settings
from app.core.errors import ForbiddenError, InvalidRequestError
from app.core.security import compute_token_digest
from app.db.base import utcnow
from app.db.models.auth_session import AuthSession
from app.db.models.verification import VerificationEvent
from app.db.session import get_db
from app.schemas.source import PublicPaperRequest, SourceVersionResponse
from app.verification.artifacts import (
    edit_revision,
    export_report,
    get_private_revision,
    revision_snapshot,
)
from app.verification.contracts import (
    TERMINAL_STATES,
    PaperComparisonCreate,
    RevisionEdit,
    RunCreate,
    VerificationNotFound,
)
from app.verification.store import (
    cancel_run,
    create_run,
    get_private_run,
    list_private_runs,
    run_snapshot,
    timestamp,
)

router = APIRouter(prefix="/partitions/{partition_id}", tags=["verification"])


def _writes_enabled(partition_id: str) -> bool:
    selected = settings.writable_verification_partitions
    return selected is None or partition_id in selected


def _require_verification_write(partition_id: str) -> None:
    if not _writes_enabled(partition_id):
        raise ForbiddenError("此分区当前未启用新的核验任务与报告编辑。")


@router.post("/source-versions/public-pdf", response_model=SourceVersionResponse)
async def freeze_public_paper(
    body: PublicPaperRequest,
    response: Response,
    scope: PartitionScope = Depends(require_editor),
    db: AsyncSession = Depends(get_db),
) -> SourceVersionResponse:
    """Fetch a user-selected original without enrolling it in the shared document index."""
    from app.verification.access import require_member
    from app.verification.sources import resolve_version
    from app.verification.web_source import import_public_pdf

    _require_verification_write(scope.partition_id)
    factory = async_sessionmaker(db.bind, expire_on_commit=False)
    await db.rollback()
    snapshot = await import_public_pdf(factory, scope.partition_id, scope.user_id, body.url)
    await require_member(db, scope.partition_id, scope.user_id, write=True)
    version = await resolve_version(
        db, scope.partition_id, snapshot.source_version_id, user_id=scope.user_id,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return SourceVersionResponse.model_validate(version)


@router.post("/verification-runs", status_code=202)
async def start_verification(
    body: RunCreate | PaperComparisonCreate,
    request: Request,
    response: Response,
    scope: PartitionScope = Depends(require_editor),
    db: AsyncSession = Depends(get_db),
) -> dict:
    _require_verification_write(scope.partition_id)
    await db.rollback()
    run = await create_run(db, scope.partition_id, scope.user_id, body)
    snapshot = run_snapshot(run)
    await db.commit()
    response.headers["Location"] = snapshot["url"]
    response.headers["Cache-Control"] = "private, no-store"
    if worker := getattr(request.app.state, "verification_worker", None):
        worker.wake()
    return snapshot


@router.get("/verification-runs")
async def find_verification_runs(
    response: Response,
    limit: int = Query(50, ge=1, le=100),
    before: str | None = None,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    response.headers["Cache-Control"] = "private, no-store"
    writable = _writes_enabled(scope.partition_id) and scope.role in {"editor", "owner"}
    response.headers["X-Cedar-Verification-Writable"] = str(writable).lower()
    return await list_private_runs(
        db, scope.partition_id, scope.user_id, limit=limit, before=before
    )


@router.get("/verification-runs/{run_id}")
async def read_verification_run(
    run_id: str,
    response: Response,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    run = await get_private_run(db, scope.partition_id, scope.user_id, run_id)
    return run_snapshot(run)


@router.post("/verification-runs/{run_id}/cancel")
async def stop_verification_run(
    run_id: str,
    response: Response,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> dict:
    await db.rollback()
    run = await cancel_run(db, scope.partition_id, scope.user_id, run_id)
    snapshot = run_snapshot(run)
    await db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return snapshot


@router.get("/verification-runs/{run_id}/events")
async def verification_events(
    run_id: str,
    request: Request,
    after: int = Query(0, ge=0),
    last_event_id: str | None = Header(None),
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    await get_private_run(db, scope.partition_id, scope.user_id, run_id)
    if last_event_id:
        try:
            event_id = int(last_event_id)
            if event_id < 0:
                raise ValueError()
            after = max(after, event_id)
        except ValueError as exc:
            raise InvalidRequestError("无效的事件游标。") from exc
    factory = async_sessionmaker(db.bind, expire_on_commit=False)
    await db.rollback()
    session_token = request.cookies.get(settings.auth_session_cookie_name)
    digest = compute_token_digest(session_token) if session_token else None
    return StreamingResponse(
        _replay_events(request, factory, scope, run_id, after, digest),
        media_type="text/event-stream",
        headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"},
    )


def _sse(kind: str, sequence: int, data: dict) -> str:
    payload = json.dumps({"sequence": sequence, **data}, ensure_ascii=False, separators=(",", ":"))
    return f"id: {sequence}\nevent: {kind}\ndata: {payload}\n\n"


async def _replay_events(
    request: Request,
    factory: async_sessionmaker[AsyncSession],
    scope: PartitionScope,
    run_id: str,
    cursor: int,
    session_digest: str | None,
) -> AsyncIterator[str]:
    next_keepalive = time.monotonic() + 15
    while not await request.is_disconnected():
        messages = []
        async with factory() as db:
            session_exists = await db.scalar(
                select(AuthSession.id).where(
                    AuthSession.user_id == scope.user_id,
                    AuthSession.token_digest == session_digest,
                    AuthSession.revoked_at.is_(None),
                    AuthSession.expires_at > utcnow(),
                )
            )
            if not session_exists:
                return
            try:
                run = await get_private_run(db, scope.partition_id, scope.user_id, run_id)
            except VerificationNotFound:
                return
            first_sequence = await db.scalar(
                select(VerificationEvent.sequence)
                .where(VerificationEvent.run_id == run_id)
                .order_by(VerificationEvent.sequence)
                .limit(1)
            )
            if cursor > run.event_sequence or (
                first_sequence is not None and cursor < first_sequence - 1
            ):
                cursor = run.event_sequence
                messages.append(_sse("reset", cursor, {"run": run_snapshot(run)}))
            else:
                events = (
                    await db.scalars(
                        select(VerificationEvent)
                        .where(
                            VerificationEvent.run_id == run_id, VerificationEvent.sequence > cursor
                        )
                        .order_by(VerificationEvent.sequence)
                        .limit(100)
                    )
                ).all()
                for event in events:
                    cursor = event.sequence
                    messages.append(
                        _sse(
                            event.kind,
                            cursor,
                            {
                                **event.payload,
                                "created_at": timestamp(event.created_at),
                            },
                        )
                    )
            terminal = run.status in TERMINAL_STATES and cursor >= run.event_sequence
        for message in messages:
            yield message
        if terminal:
            return
        if not messages:
            if time.monotonic() >= next_keepalive:
                yield ": keepalive\n\n"
                next_keepalive = time.monotonic() + 15
            await asyncio.sleep(0.5)


@router.get("/artifacts/{artifact_id}/revisions/{revision}")
async def read_report_revision(
    artifact_id: str,
    revision: int,
    response: Response,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    artifact, item = await get_private_revision(
        db, scope.partition_id, scope.user_id, artifact_id, revision
    )
    return revision_snapshot(artifact, item)


@router.post("/artifacts/{artifact_id}/revisions")
async def save_report_revision(
    artifact_id: str,
    body: RevisionEdit,
    response: Response,
    scope: PartitionScope = Depends(require_editor),
    db: AsyncSession = Depends(get_db),
) -> dict:
    _require_verification_write(scope.partition_id)
    await db.rollback()
    artifact, item = await edit_revision(db, scope.partition_id, scope.user_id, artifact_id, body)
    snapshot = revision_snapshot(artifact, item)
    await db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return snapshot


@router.get("/artifacts/{artifact_id}/revisions/{revision}/export")
async def download_report_revision(
    artifact_id: str,
    revision: int,
    request: Request,
    format: Literal["md", "csv"] = "md",
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> Response:
    artifact, item = await get_private_revision(
        db, scope.partition_id, scope.user_id, artifact_id, revision
    )
    query = urlencode({"artifact": artifact.id, "revision": item.revision})
    origin = settings.public_origin if settings.app_env == "production" else str(request.base_url)
    report_url = f"{origin.rstrip('/')}/#/verification/{scope.partition_id}/{item.run_id}?{query}"
    return Response(
        export_report(revision_snapshot(artifact, item), format, report_url=report_url),
        media_type="text/markdown" if format == "md" else "text/csv",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'attachment; filename="verification-r{revision}.{format}"',
            "X-Content-Type-Options": "nosniff",
        },
    )
