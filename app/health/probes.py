"""Non-billable dependency diagnostics for readiness and local startup."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
from qdrant_client import AsyncQdrantClient
from sqlalchemy import text

from app.agent.mode_strategy import mode_strategy_runtime
from app.core.config import settings

HealthDetail = dict[str, Any]


async def probe_ollama(
    *,
    enabled: bool | None = None,
    base_url: str | None = None,
    model: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> HealthDetail:
    """Distinguish disabled, unreachable, missing, installed, and loaded states."""
    is_enabled = (
        settings.ollama_intent_router_enabled if enabled is None else enabled
    )
    target_model = model or settings.ollama_model
    common: HealthDetail = {
        "required": False,
        "healthy": True,
        "enabled": is_enabled,
        "model": target_model,
        "fallback": "deepseek_then_heuristic",
    }
    if not is_enabled:
        return {**common, "status": "disabled"}

    endpoint = (base_url or settings.ollama_base_url).rstrip("/")
    timeout = min(settings.ollama_intent_timeout_seconds, 0.5)
    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            trust_env=False,
            transport=transport,
        ) as client:
            tags_response = await client.get(f"{endpoint}/api/tags")
            tags_response.raise_for_status()
            installed = _ollama_model_names(tags_response.json())

            running: set[str] = set()
            try:
                running_response = await client.get(f"{endpoint}/api/ps")
                running_response.raise_for_status()
                running = _ollama_model_names(running_response.json())
            except (httpx.HTTPError, ValueError, TypeError):
                # Older Ollama builds may not expose /api/ps.
                pass
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        return {
            **common,
            "status": "unreachable",
            "reason": type(exc).__name__,
        }

    if target_model not in installed:
        return {**common, "status": "model_missing"}
    if target_model in running:
        return {**common, "status": "loaded"}
    return {**common, "status": "installed"}


def _ollama_model_names(payload: Any) -> set[str]:
    if not isinstance(payload, dict):
        return set()
    names: set[str] = set()
    for item in payload.get("models", []):
        if not isinstance(item, dict):
            continue
        for key in ("name", "model"):
            value = item.get(key)
            if isinstance(value, str) and value:
                names.add(value)
    return names


async def _probe_sqlite() -> HealthDetail:
    try:
        from app.db.session import engine

        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        return {"status": "ok", "healthy": True, "required": True}
    except Exception as exc:
        return {
            "status": "error",
            "healthy": False,
            "required": True,
            "reason": type(exc).__name__,
        }


async def _probe_qdrant() -> HealthDetail:
    try:
        client = AsyncQdrantClient(
            url=settings.qdrant_url,
            api_key=settings.qdrant_api_key or None,
            check_compatibility=False,
            timeout=3,
        )
        try:
            await client.get_collections()
        finally:
            await client.close()
        return {"status": "ok", "healthy": True, "required": True}
    except Exception as exc:
        return {
            "status": "error",
            "healthy": False,
            "required": True,
            "reason": type(exc).__name__,
        }


def _config_details() -> HealthDetail:
    deepseek_configured = bool(settings.deepseek_api_key.get_secret_value())
    tavily_configured = bool(settings.tavily_api_key.get_secret_value())
    return {
        "status": "ok" if deepseek_configured else "error",
        "healthy": deepseek_configured,
        "required": True,
        "deepseek": {
            "configured": deepseek_configured,
            "model": settings.deepseek_model,
            "network_probe": False,
        },
        "tavily": {
            "enabled": settings.web_search_enabled,
            "configured": tavily_configured,
            "network_probe": False,
        },
    }


def _embedding_details() -> HealthDetail:
    from app.embeddings.profile import embedding_profile

    enabled = settings.embedding_provider != "none"
    return {
        "status": "configured" if enabled else "disabled",
        "healthy": True,
        "required": False,
        "provider": settings.embedding_provider,
        "model": settings.embedding_model if enabled else None,
        "dimension": settings.embedding_dimension if enabled else None,
        "profile": embedding_profile(),
        "network_probe": False,
    }


def _reranker_details() -> HealthDetail:
    enabled = settings.reranker_provider != "none"
    return {
        "status": "configured" if enabled else "disabled",
        "healthy": True,
        "required": False,
        "provider": settings.reranker_provider,
        "model": settings.reranker_model if enabled else None,
        "network_probe": False,
    }


def _job_worker_details() -> HealthDetail:
    from app.jobs.runtime import job_runtime_status

    status = job_runtime_status()
    return {
        "status": status,
        "healthy": status == "ok",
        "required": True,
    }


def aggregate_health(details: dict[str, HealthDetail]) -> dict[str, Any]:
    """Build the backward-compatible top-level readiness response."""
    required_healthy = all(
        bool(detail.get("healthy"))
        for detail in details.values()
        if detail.get("required")
    )
    return {
        "status": "ok" if required_healthy else "degraded",
        "checks": {
            name: str(detail.get("status", "unknown"))
            for name, detail in details.items()
        },
        "details": details,
    }


async def build_health_report() -> dict[str, Any]:
    """Probe local dependencies without calling paid model/search APIs."""
    sqlite, qdrant, ollama = await asyncio.gather(
        _probe_sqlite(),
        _probe_qdrant(),
        probe_ollama(),
    )
    return aggregate_health(
        {
            "sqlite": sqlite,
            "qdrant": qdrant,
            "config": _config_details(),
            "embedding": _embedding_details(),
            "reranker": _reranker_details(),
            "job_worker": _job_worker_details(),
            "ollama": ollama,
            "mode_strategy": mode_strategy_runtime(),
        }
    )
