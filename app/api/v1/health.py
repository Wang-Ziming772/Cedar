"""Health check endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(tags=["health"])


@router.get("/live")
async def health_live() -> dict:
    """Liveness probe: process is accepting requests."""
    return {"status": "ok"}


@router.get("/ready")
async def health_ready() -> dict:
    """Return detailed diagnostics without calling paid external APIs."""
    from app.health.probes import build_health_report

    return await build_health_report()


@router.get("/workspace")
async def workspace_ready(request: Request) -> JSONResponse:
    from app.core.config import settings
    from app.db.session import async_session
    from app.retrieval.verification import probe_active_generation

    report = await health_ready()
    worker = getattr(request.app.state, "verification_worker", None)
    worker_ready = bool(worker and worker.responsive)
    enabled = settings.writable_verification_partitions != frozenset()
    try:
        async with async_session() as db:
            active_index = await probe_active_generation(db)
    except Exception:
        active_index = "unavailable"
    ok = (
        report["status"] == "ok"
        and active_index in {"ok", "empty", "rebuild_required"}
        and (worker_ready or not enabled)
    )
    return JSONResponse(
        {
            **report,
            "version": request.app.version,
            "status": "ok" if ok else "degraded",
            "verification": {
                "accepting_tasks": enabled and worker_ready,
                "mode": "workbench" if enabled else "read_only",
                "active_index_sample": active_index,
            },
        },
        status_code=200 if ok else 503,
    )
