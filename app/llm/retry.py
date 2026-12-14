"""Application-level retries for transient LLM transport and provider failures."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from app.core.config import settings


def _is_transient_llm_error(exc: BaseException) -> bool:
    """Return whether an exception chain represents a retryable provider failure."""
    current: BaseException | None = exc
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if isinstance(current, (httpx.TimeoutException, httpx.TransportError)):
            return True
        status_code = getattr(current, "status_code", None)
        if status_code == 429 or (
            isinstance(status_code, int) and 500 <= status_code <= 599
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


async def ainvoke_with_transient_retry(
    runnable: Any,
    input_value: Any,
    *,
    max_retries: int | None = None,
) -> Any:
    """Invoke a LangChain runnable, retrying only timeouts, transport, 429, and 5xx."""
    retries = settings.deepseek_max_retries if max_retries is None else max_retries
    attempt = 0
    while True:
        try:
            from app.verification.policy import check_legacy_outbound

            await check_legacy_outbound("model")
            return await runnable.ainvoke(input_value)
        except Exception as exc:
            if attempt >= retries or not _is_transient_llm_error(exc):
                raise
            await asyncio.sleep(min(
                settings.deepseek_retry_base_delay_seconds * (2**attempt),
                settings.deepseek_retry_max_delay_seconds,
            ))
            attempt += 1
