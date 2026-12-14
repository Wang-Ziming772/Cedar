"""Isolated evaluation entry point for the historical chat arm's model budget."""

from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path

import httpx

from app.llm import factory
from app.llm.deepseek import build_deepseek
from app.llm.token_budget import TokenBudget
from app.main import create_app
from app.verification.contracts import BUDGET_LIMITS

_active: ContextVar[dict | None] = ContextVar("legacy_trial_budget", default=None)


async def _reserve(request: httpx.Request) -> httpx.Request:
    ledger = _active.get()
    if ledger is None:
        return request
    body = json.loads(await request.aread())
    input_size = TokenBudget.count_tokens(json.dumps(body["messages"], ensure_ascii=False)) + 48
    field = "max_completion_tokens" if "max_completion_tokens" in body else "max_tokens"
    requested = int(body[field])
    output_size = min(requested, BUDGET_LIMITS["output_tokens"] - ledger["output_tokens"])
    if output_size < 1:
        ledger["blocked"] += 1
        raise RuntimeError("Historical evaluation arm exhausted its output budget.")
    if output_size < requested:
        # The legacy default can exceed an entire workbench task's output allowance.
        # Relay the identical request with the allowed completion length on the wire.
        body[field] = output_size
        encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        headers = request.headers.copy()
        headers["content-length"] = str(len(encoded))
        request = httpx.Request(
            request.method,
            request.url,
            headers=headers,
            content=encoded,
            extensions=request.extensions.copy(),
        )
        ledger["clipped"] += 1
    charge = {"model": 1, "input_tokens": input_size, "output_tokens": output_size}
    if any(ledger[key] + cost > BUDGET_LIMITS[key] for key, cost in charge.items()):
        ledger["blocked"] += 1
        raise RuntimeError("Historical evaluation arm reached the task budget.")
    for key, cost in charge.items():
        ledger[key] += cost
    request.extensions["cedar_trial_charge"] = charge
    return request


async def _settle(response: httpx.Response) -> None:
    ledger = _active.get()
    charge = response.request.extensions.get("cedar_trial_charge")
    if ledger is None or charge is None:
        return
    body = await response.aread()
    if not response.is_success:
        return
    if "text/event-stream" in response.headers.get("content-type", ""):
        messages = (line[6:] for line in body.splitlines() if line.startswith(b"data: {"))
        usage = next((u for line in messages if (u := json.loads(line).get("usage"))), {})
    else:
        usage = json.loads(body).get("usage") or {}
    if "prompt_tokens" in usage and "completion_tokens" in usage:
        ledger["input_tokens"] += usage["prompt_tokens"] - charge["input_tokens"]
        ledger["output_tokens"] += usage["completion_tokens"] - charge["output_tokens"]
        ledger["settled"] += 1


class _MeteredClient(httpx.AsyncClient):
    async def send(self, request, **options):
        response = await super().send(await _reserve(request), **options)
        await _settle(response)
        return response


def _metered_model(*, thinking: bool):
    client = _MeteredClient()
    return build_deepseek(thinking=thinking, http_async_client=client)


app = create_app()
_application_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _metered_lifespan(application):
    original = factory.build_deepseek
    factory.build_deepseek = _metered_model
    try:
        async with _application_lifespan(application):
            yield
    finally:
        factory.build_deepseek = original


app.router.lifespan_context = _metered_lifespan


@app.middleware("http")
async def meter_legacy_request(request, call_next):
    path = request.url.path
    if request.method != "POST" or not path.endswith("/messages") or "/conversations/" not in path:
        return await call_next(request)
    ledger = {
        "model": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "settled": 0,
        "blocked": 0,
        "clipped": 0,
    }
    token = _active.set(ledger)
    started = time.monotonic()
    try:
        async with asyncio.timeout(BUDGET_LIMITS["active_seconds"]):
            return await call_next(request)
    finally:
        _active.reset(token)
        record = {
            **ledger,
            "conversation_id": path.split("/")[-2],
            "seconds": round(time.monotonic() - started, 3),
        }
        with Path(os.environ["CEDAR_EVAL_LEDGER"]).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")
