"""Authorized frozen-source and evidence endpoints."""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import PartitionScope, get_partition_scope, require_editor
from app.db.session import get_db
from app.jobs.queue import enqueue_job
from app.jobs.runtime import notify_job_worker
from app.schemas.source import (
    AttachSourceVersionRequest,
    EvidenceResponse,
    EvidenceSpanResponse,
    SourcePreviewResponse,
    SourceVersionResponse,
)
from app.verification.reading import pending_originals
from app.verification.sources import (
    attach_document_version,
    get_span,
    list_spans,
    list_versions,
    read_original,
    resolve_build,
    resolve_version,
)

router = APIRouter(prefix="/partitions/{partition_id}", tags=["sources"])


@router.get("/source-versions", response_model=list[SourceVersionResponse])
async def source_versions(
    response: Response,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
    kb_id: str | None = Query(default=None),
    public_pdfs_only: bool = Query(default=False),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
) -> list[SourceVersionResponse]:
    response.headers["Cache-Control"] = "private, no-store"
    versions = await list_versions(
        db,
        scope.partition_id,
        kb_id=kb_id,
        public_pdfs_for=scope.user_id if public_pdfs_only else None,
        offset=offset,
        limit=limit,
    )
    pending = await pending_originals(db, scope.partition_id, versions)
    return [
        SourceVersionResponse.model_validate(version).model_copy(
            update={"read_on_demand": version.id in pending}
        )
        for version in versions
    ]


@router.post(
    "/sources/{source_id}/versions",
    response_model=SourceVersionResponse,
    status_code=201,
)
async def attach_version(
    source_id: str,
    data: AttachSourceVersionRequest,
    scope: PartitionScope = Depends(require_editor),
    db: AsyncSession = Depends(get_db),
) -> SourceVersionResponse:
    version = await attach_document_version(
        db,
        scope.partition_id,
        source_id,
        data.document_id,
        data.label,
        published_at=data.published_at,
        effective_at=data.effective_at,
        date_provenance={"provided_by": scope.user_id, "citation": data.date_provenance}
        if data.date_provenance or data.published_at or data.effective_at
        else None,
    )
    if version.active_generation_id is None and version.active_build_id is None:
        await enqueue_job(
            db,
            job_type="source_index",
            target_id=version.id,
            partition_id=scope.partition_id,
        )
    await db.commit()
    notify_job_worker()
    return SourceVersionResponse.model_validate(version)


@router.get("/source-versions/{version_id}/preview", response_model=SourcePreviewResponse)
async def preview_source(
    version_id: str,
    request: Request,
    response: Response,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
    build_id: str | None = Query(default=None),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
) -> SourcePreviewResponse:
    response.headers["Cache-Control"] = "private, no-store"
    version = await resolve_version(db, scope.partition_id, version_id, user_id=scope.user_id)
    build = await resolve_build(db, version, build_id)
    spans = await list_spans(
        db,
        scope.partition_id,
        version_id,
        build_id=build.id if build else None,
        user_id=scope.user_id,
        offset=offset,
        limit=limit + 1,
    )
    original_url = None
    if version.original_path:
        original_url = request.url_for(
            "source_original",
            partition_id=scope.partition_id,
            version_id=version.id,
        ).path
    return SourcePreviewResponse(
        source=SourceVersionResponse.model_validate(version),
        parse_build_id=build.id if build else None,
        spans=[EvidenceSpanResponse.model_validate(span) for span in spans[:limit]],
        original_url=original_url,
        next_offset=offset + limit if len(spans) > limit else None,
        coverage=build.coverage if build else version.coverage,
    )


@router.get("/source-versions/{version_id}/original", name="source_original")
async def original_source(
    version_id: str,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> Response:
    from app.verification.access import require_member

    version = await resolve_version(db, scope.partition_id, version_id, user_id=scope.user_id)
    body = await read_original(version)
    await require_member(db, scope.partition_id, scope.user_id)
    await resolve_version(db, scope.partition_id, version_id, user_id=scope.user_id)
    if version.kind == "web" and version.mime_type == "application/pdf":
        media_type, disposition, filename = "application/pdf", "inline", "source.pdf"
    elif version.kind == "web":
        media_type, disposition, filename = "text/plain", "attachment", "official-source.txt"
    elif version.original_name.lower().endswith(".pdf"):
        media_type, disposition, filename = "application/pdf", "inline", version.original_name
    else:
        media_type = "application/octet-stream"
        disposition, filename = "attachment", version.original_name
    return Response(
        body,
        media_type=media_type,
        headers={
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(filename, safe='')}",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/evidence/{span_id}", response_model=EvidenceResponse)
async def read_evidence(
    span_id: str,
    response: Response,
    scope: PartitionScope = Depends(get_partition_scope),
    db: AsyncSession = Depends(get_db),
) -> EvidenceResponse:
    response.headers["Cache-Control"] = "private, no-store"
    span = await get_span(db, scope.partition_id, span_id, user_id=scope.user_id)
    version = await resolve_version(
        db, scope.partition_id, span.source_version_id, user_id=scope.user_id
    )
    return EvidenceResponse(
        **EvidenceSpanResponse.model_validate(span).model_dump(),
        source=SourceVersionResponse.model_validate(version),
    )
