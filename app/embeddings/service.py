"""Shared response validation for optional inference services."""

from __future__ import annotations

import math
from typing import Any

import httpx
from pydantic import SecretStr


class InferenceError(RuntimeError):
    """Diagnostics intentionally omit credentials, input text and response bodies."""


def authorization(key: SecretStr) -> dict[str, str]:
    token = key.get_secret_value().strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def ordered_results(response: httpx.Response, field: str, count: int) -> list[dict[str, Any]]:
    """Reject missing, duplicated, and out-of-range indices before mapping to passages."""
    if not response.is_success:
        raise InferenceError(f"Inference request failed (HTTP {response.status_code})")
    try:
        payload = response.json()
    except (ValueError, UnicodeError):
        raise InferenceError("Expected a JSON response from the inference service") from None
    rows = payload.get(field) if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) != count:
        raise InferenceError("Unexpected inference result count")
    by_index: dict[int, dict[str, Any]] = {}
    for row in rows:
        index = row.get("index") if isinstance(row, dict) else None
        if type(index) is not int or not 0 <= index < count or index in by_index:
            raise InferenceError("Invalid inference result index")
        by_index[index] = row
    return [by_index[i] for i in range(count)]


def number(value: Any) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise InferenceError("Expected a numeric inference result")
    try:
        if math.isfinite(value):
            return float(value)
    except OverflowError:
        pass
    raise InferenceError("Non-finite inference result")
