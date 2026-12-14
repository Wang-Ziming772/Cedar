"""Dependency checks for Cedar's native Windows startup workflow."""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


def load_env_file(path: Path) -> dict[str, str]:
    """Parse the simple KEY=VALUE subset used by this project's .env."""
    values: dict[str, str] = {}
    text = path.read_text(encoding="utf-8-sig")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        values[key] = value
    return values


def is_placeholder(value: str | None) -> bool:
    normalized = (value or "").strip().lower()
    if not normalized:
        return True
    if normalized.startswith("<") and normalized.endswith(">"):
        return True
    return any(
        marker in normalized for marker in ("change-me", "changeme", "replace-me", "your-api-key")
    )


def validate_required_settings(values: dict[str, str]) -> list[str]:
    errors: list[str] = []
    pepper = values.get("AUTH_TOKEN_PEPPER", "")
    if is_placeholder(pepper) or len(pepper) < 32:
        errors.append("AUTH_TOKEN_PEPPER must be at least 32 non-placeholder characters.")
    if is_placeholder(values.get("DEEPSEEK_API_KEY")):
        errors.append("DEEPSEEK_API_KEY is not configured.")
    web_enabled = values.get("WEB_SEARCH_ENABLED", "false").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    if web_enabled and is_placeholder(values.get("TAVILY_API_KEY")):
        errors.append("TAVILY_API_KEY is required while WEB_SEARCH_ENABLED is enabled.")
    return errors


def inspect_ollama_tags(payload: Any, model: str) -> str:
    names: set[str] = set()
    if isinstance(payload, dict):
        for item in payload.get("models", []):
            if not isinstance(item, dict):
                continue
            for key in ("name", "model"):
                value = item.get(key)
                if isinstance(value, str) and value:
                    names.add(value)
    return "installed" if model in names else "model_missing"


def native_runtime_errors(repo_root: Path) -> list[str]:
    bundled = repo_root / "runtime" / "python" / "python.exe"
    required = {
        "Cedar Python environment": bundled
        if bundled.is_file()
        else repo_root / ".venv" / "Scripts" / "python.exe",
        "native Qdrant": repo_root / "tools" / "qdrant" / "qdrant.exe",
    }
    return [f"Missing {name}: {path}" for name, path in required.items() if not path.is_file()]


def native_qdrant_endpoint(url: str) -> tuple[str, int]:
    message = "QDRANT_URL must be a local HTTP endpoint such as http://127.0.0.1:6333."
    url = url.strip()
    try:
        endpoint = urlsplit(url)
        host = endpoint.hostname or ""
        port = endpoint.port
        address = ip_address("127.0.0.1" if host == "localhost" else host)
    except ValueError as error:
        raise ValueError(message) from error
    if (
        endpoint.scheme != "http"
        or not address.is_loopback
        or endpoint.username is not None
        or endpoint.path not in {"", "/"}
        or "?" in url
        or "#" in url
        or port == 0
    ):
        raise ValueError(message)
    return str(address), 6333 if port is None else port


def _port_in_use(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def _ollama_check(values: dict[str, str]) -> tuple[str, str]:
    enabled = values.get("OLLAMA_INTENT_ROUTER_ENABLED", "false").lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    if not enabled:
        return "disabled", "Ollama intent router is disabled."
    base_url = values.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
    model = values.get("OLLAMA_MODEL", "qwen3.5:9b-q4_K_M")
    try:
        with urllib.request.urlopen(f"{base_url}/api/tags", timeout=3) as response:
            payload = json.load(response)
    except (OSError, ValueError, urllib.error.URLError):
        return "unreachable", "Ollama is unavailable; Cedar will use its configured fallback."
    state = inspect_ollama_tags(payload, model)
    if state == "model_missing":
        return state, f"Ollama is running but model {model} is missing."
    return state, f"Ollama model {model} is installed."


def run_preflight(
    repo_root: Path, qdrant_grpc_port: int | None = None, profile_root: Path | None = None
) -> int:
    env_path = (profile_root or repo_root) / ".env"
    errors: list[str] = []
    warnings: list[str] = []
    if not env_path.exists():
        errors.append("Missing .env; copy .env.example and configure the required values.")
        values: dict[str, str] = {}
    else:
        values = load_env_file(env_path)
        errors.extend(validate_required_settings(values))

    errors.extend(native_runtime_errors(repo_root))
    try:
        api_port = int(values.get("PROXY_HTTP_PORT", "8080"))
        if not 1 <= api_port <= 65535:
            raise ValueError
    except ValueError:
        errors.append("PROXY_HTTP_PORT must be a valid port number.")
        api_port = None
    else:
        if _port_in_use("127.0.0.1", api_port):
            warnings.append(f"Cedar API port {api_port} is already in use.")

    try:
        qdrant_host, qdrant_http_port = native_qdrant_endpoint(
            os.environ.get("QDRANT_URL", values.get("QDRANT_URL", "http://127.0.0.1:6333"))
        )
    except ValueError as error:
        errors.append(str(error))
    else:
        if qdrant_http_port == api_port:
            errors.append("QDRANT_URL must use a different port from PROXY_HTTP_PORT.")
        elif _port_in_use(qdrant_host, qdrant_http_port):
            warnings.append(f"Qdrant HTTP port {qdrant_http_port} is already in use.")
        if qdrant_grpc_port is not None:
            if not 1 <= qdrant_grpc_port <= 65535 or qdrant_grpc_port in (
                api_port,
                qdrant_http_port,
            ):
                errors.append("Qdrant gRPC must use a valid port separate from both HTTP ports.")
            elif _port_in_use(qdrant_host, qdrant_grpc_port):
                warnings.append(f"Qdrant gRPC port {qdrant_grpc_port} is already in use.")

    ollama_state, ollama_message = _ollama_check(values)
    if ollama_state in {"unreachable", "model_missing"}:
        warnings.append(ollama_message)
    else:
        print(f"[OK] {ollama_message}")
    for warning in warnings:
        print(f"[WARN] {warning}")
    for error in errors:
        print(f"[ERROR] {error}")
    if errors:
        return 1
    print("Native Windows preflight passed.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Cedar native Windows preflight")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--qdrant-grpc-port", type=int)
    parser.add_argument("--profile-root", type=Path)
    args = parser.parse_args()
    return run_preflight(args.root.resolve(), args.qdrant_grpc_port, args.profile_root)


if __name__ == "__main__":
    sys.exit(main())
