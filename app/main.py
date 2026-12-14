"""FastAPI application factory."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from app.api.error_handlers import register_error_handlers
from app.core.config import settings
from app.core.errors import CsrfInvalidError
from app.core.logging import get_logger, setup_logging

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan — ensure data directories exist and scan for recovery tasks."""
    setup_logging(settings.log_level)
    settings.data_path.mkdir(parents=True, exist_ok=True)
    settings.files_path.mkdir(parents=True, exist_ok=True)

    from app.services.bootstrap import ensure_initial_admin
    if await ensure_initial_admin():
        logger.info("initial_admin_created")

    from app.agent.runtime import start_agent_runtime, stop_agent_runtime
    from app.db.session import async_session
    from app.jobs.runtime import start_job_runtime, stop_job_runtime
    from app.verification.engine import execute_verification
    from app.verification.runtime import VerificationWorker

    await start_job_runtime()
    try:
        await start_agent_runtime()
        worker = VerificationWorker(async_session, execute_verification)
        app.state.verification_worker = worker
        try:
            if settings.writable_verification_partitions != frozenset():
                await worker.start()
            yield
        finally:
            await worker.stop()
            await stop_agent_runtime()
    finally:
        await stop_job_runtime()


def create_app() -> FastAPI:
    app = FastAPI(
        title="Cedar · Agentic-RAG",
        version="2.0.0rc2",
        lifespan=lifespan,
        docs_url="/docs" if settings.is_development else None,
        redoc_url=None,
    )

    # CORS — same-origin in production; development allows localhost
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.trusted_origins_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
        allow_headers=["Content-Type", "X-CSRF-Token", "X-Request-ID", "Last-Event-ID"],
        expose_headers=["X-Cedar-Verification-Writable", "Location"],
    )

    @app.middleware("http")
    async def csrf_protection(request: Request, call_next):
        """Protect every authenticated, state-changing API request uniformly."""
        unsafe = request.method in {"POST", "PUT", "PATCH", "DELETE"}
        login_path = "/api/v1/auth/login"
        has_session = settings.auth_session_cookie_name in request.cookies
        if unsafe and request.url.path != login_path and has_session:
            from app.api.deps import validate_csrf_values

            try:
                validate_csrf_values(
                    request.headers.get("Origin", ""),
                    request.headers.get("X-CSRF-Token"),
                    request.cookies.get(settings.auth_csrf_cookie_name),
                )
            except CsrfInvalidError as exc:
                return JSONResponse(
                    status_code=exc.status_code,
                    content={"error": {"code": exc.code, "message": exc.message}},
                )
        return await call_next(request)

    # ── API Routers ──────────────────────────────────────────────

    # Health (no auth required)
    from app.api.v1.health import router as health_router
    app.include_router(health_router, prefix="/api/v1/health", tags=["health"])

    # Auth
    from app.api.v1.auth import router as auth_router
    app.include_router(auth_router, prefix="/api/v1")

    # Partitions & Members
    from app.api.v1.partitions import router as partitions_router
    app.include_router(partitions_router, prefix="/api/v1")

    # Knowledge Bases — mounted at /partitions/{partition_id}/knowledge-bases
    try:
        from app.api.v1.knowledge_bases import router as kb_router
        app.include_router(
            kb_router,
            prefix="/api/v1/partitions/{partition_id}/knowledge-bases",
            tags=["knowledge-bases"],
        )
    except ImportError:
        logger.debug("knowledge_bases_router_not_available")

    # Documents
    try:
        from app.api.v1.documents import router as documents_router
        app.include_router(documents_router, prefix="/api/v1", tags=["documents"])
    except ImportError:
        logger.debug("documents_router_not_available")

    # Dashboard
    try:
        from app.api.v1.dashboard import router as dashboard_router
        app.include_router(dashboard_router, prefix="/api/v1", tags=["dashboard"])
    except ImportError:
        logger.debug("dashboard_router_not_available")

    # Web Search
    try:
        from app.api.v1.web_search import router as web_router
        app.include_router(web_router, prefix="/api/v1", tags=["web-search"])
    except ImportError:
        logger.debug("web_search_router_not_available")

    # Chat / Conversations / Messages / SSE
    from app.api.v1.chat import router as chat_router
    app.include_router(chat_router, prefix="/api/v1")
    from app.api.v1.sources import router as source_router
    from app.api.v1.verification import router as verification_router
    from app.verification.policy import router as policy_router

    for router in (source_router, verification_router, policy_router):
        app.include_router(router, prefix="/api/v1")

    register_error_handlers(app)

    @app.get("/desktop/assets/{asset_path:path}")
    async def desktop_asset(asset_path: str):
        assets_root = (settings.desktop_frontend_dir / "assets").resolve()
        candidate = (assets_root / asset_path).resolve()
        if (
            assets_root.exists()
            and candidate.is_file()
            and candidate.is_relative_to(assets_root)
        ):
            return FileResponse(
                candidate,
                headers={"Cache-Control": "public, max-age=31536000, immutable"},
            )
        return JSONResponse(
            status_code=404,
            content={"error": {"code": "ASSET_NOT_FOUND", "message": "Desktop asset not found."}},
        )

    @app.get("/", include_in_schema=False)
    @app.get("/desktop")
    @app.get("/desktop/")
    @app.get("/desktop/index.html")
    async def desktop_root():
        current_desktop_dir = settings.desktop_frontend_dir
        desktop_index = current_desktop_dir / "index.html"
        if desktop_index.exists():
            return FileResponse(desktop_index, headers={"Cache-Control": "no-cache"})
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "code": "DESKTOP_FRONTEND_MISSING",
                    "message": "Desktop frontend bundle has not been built yet.",
                }
            },
        )

    return app


app = create_app()
