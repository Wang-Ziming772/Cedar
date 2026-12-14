"""Dependency diagnostics for the v1.1.1 readiness report."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from app.core.config import settings
from app.health import probes
from app.health.probes import aggregate_health, probe_ollama


@pytest.mark.asyncio
async def test_ollama_probe_reports_disabled_without_network() -> None:
    result = await probe_ollama(enabled=False)

    assert result["status"] == "disabled"
    assert result["healthy"] is True
    assert result["fallback"] == "deepseek_then_heuristic"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tags_payload", "running_payload", "expected_status"),
    [
        ({"models": []}, {"models": []}, "model_missing"),
        (
            {"models": [{"name": "qwen3.5:9b-q4_K_M"}]},
            {"models": []},
            "installed",
        ),
        (
            {"models": [{"name": "qwen3.5:9b-q4_K_M"}]},
            {"models": [{"name": "qwen3.5:9b-q4_K_M"}]},
            "loaded",
        ),
    ],
)
async def test_ollama_probe_distinguishes_model_states(
    tags_payload,
    running_payload,
    expected_status,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = tags_payload if request.url.path == "/api/tags" else running_payload
        return httpx.Response(200, json=payload)

    result = await probe_ollama(
        enabled=True,
        base_url="http://ollama.test",
        model="qwen3.5:9b-q4_K_M",
        transport=httpx.MockTransport(handler),
    )

    assert result["status"] == expected_status
    assert result["healthy"] is True


@pytest.mark.asyncio
async def test_ollama_probe_reports_unreachable_and_fallback() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    result = await probe_ollama(
        enabled=True,
        base_url="http://ollama.test",
        model="qwen3.5:9b-q4_K_M",
        transport=httpx.MockTransport(handler),
    )

    assert result["status"] == "unreachable"
    assert result["healthy"] is True
    assert result["fallback"] == "deepseek_then_heuristic"


@pytest.mark.asyncio
async def test_optional_ollama_probe_uses_a_short_connect_budget() -> None:
    """An unavailable optional router must not hold readiness for seconds."""

    class TimeoutTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            connect_timeout = float(request.extensions["timeout"]["connect"])
            await asyncio.sleep(connect_timeout)
            raise httpx.ConnectTimeout("simulated connect timeout", request=request)

    started = time.perf_counter()
    result = await probe_ollama(
        enabled=True,
        base_url="http://ollama.test",
        model="qwen3.5:9b-q4_K_M",
        transport=TimeoutTransport(),
    )
    elapsed = time.perf_counter() - started

    assert result["status"] == "unreachable"
    assert elapsed < 1.0


def test_optional_failure_does_not_degrade_required_health() -> None:
    report = aggregate_health(
        {
            "sqlite": {"status": "ok", "healthy": True, "required": True},
            "qdrant": {"status": "ok", "healthy": True, "required": True},
            "ollama": {"status": "unreachable", "healthy": True, "required": False},
        }
    )

    assert report["status"] == "ok"
    assert report["checks"]["ollama"] == "unreachable"


def test_required_failure_degrades_health() -> None:
    report = aggregate_health(
        {
            "sqlite": {"status": "ok", "healthy": True, "required": True},
            "qdrant": {"status": "error", "healthy": False, "required": True},
        }
    )

    assert report["status"] == "degraded"
    assert report["details"]["qdrant"]["required"] is True


@pytest.mark.asyncio
async def test_readiness_reports_stage_d_mode_strategy_v2(
    monkeypatch,
) -> None:
    """Readiness must expose the active Stage D strategy without making it required."""

    async def required_ok():
        return {"status": "ok", "healthy": True, "required": True}

    async def optional_ok():
        return {"status": "disabled", "healthy": True, "required": False}

    def required_detail_ok():
        return {"status": "ok", "healthy": True, "required": True}

    monkeypatch.setattr(probes, "_probe_sqlite", required_ok)
    monkeypatch.setattr(probes, "_probe_qdrant", required_ok)
    monkeypatch.setattr(probes, "probe_ollama", optional_ok)
    monkeypatch.setattr(probes, "_config_details", required_detail_ok)
    monkeypatch.setattr(probes, "_embedding_details", required_detail_ok)
    monkeypatch.setattr(probes, "_job_worker_details", required_detail_ok)
    monkeypatch.setattr(settings, "agent_mode_strategy_v2_enabled", True)

    report = await probes.build_health_report()

    assert report["status"] == "ok"
    assert report["checks"]["mode_strategy"] == "v2"
    assert report["details"]["mode_strategy"] == {
        "status": "v2",
        "healthy": True,
        "required": False,
        "requested": True,
        "available": True,
        "active": True,
        "fallback": None,
    }
