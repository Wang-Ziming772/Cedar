"""Pure preflight checks for the one-command startup workflow."""

from __future__ import annotations

import pytest

from scripts.preflight import (
    inspect_ollama_tags,
    is_placeholder,
    load_env_file,
    native_qdrant_endpoint,
    validate_required_settings,
)


def test_load_env_file_parses_comments_export_and_quotes(tmp_path) -> None:
    pepper = "mock" * 8
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\ufeff# comment\n"
        f"export AUTH_TOKEN_PEPPER='{pepper}'\n"
        'DEEPSEEK_API_KEY=\"offline-test-value\"\n'
        "EMPTY=\n",
        encoding="utf-8",
    )

    values = load_env_file(env_file)

    assert values["AUTH_TOKEN_PEPPER"] == pepper
    assert values["DEEPSEEK_API_KEY"] == "offline-test-value"
    assert values["EMPTY"] == ""


def test_placeholder_detection_catches_empty_and_template_values() -> None:
    assert is_placeholder("") is True
    assert is_placeholder("<your-api-key>") is True
    assert is_placeholder("change-me") is True
    assert is_placeholder("real-secret-value") is False


def test_required_settings_report_actionable_errors() -> None:
    errors = validate_required_settings(
        {
            "AUTH_TOKEN_PEPPER": "short",
            "DEEPSEEK_API_KEY": "<your-api-key>",
            "WEB_SEARCH_ENABLED": "true",
            "TAVILY_API_KEY": "",
        }
    )

    assert any("AUTH_TOKEN_PEPPER" in error for error in errors)
    assert any("DEEPSEEK_API_KEY" in error for error in errors)
    assert any("TAVILY_API_KEY" in error for error in errors)


def test_tavily_is_optional_when_web_search_is_disabled() -> None:
    errors = validate_required_settings(
        {
            "AUTH_TOKEN_PEPPER": "mock" * 8,
            "DEEPSEEK_API_KEY": "real-key",
            "WEB_SEARCH_ENABLED": "false",
            "TAVILY_API_KEY": "",
        }
    )

    assert errors == []


def test_inspect_ollama_tags_matches_exact_configured_model() -> None:
    payload = {
        "models": [
            {"name": "qwen3.5:9b-q4_K_M"},
            {"model": "qwen3.5:4b"},
        ]
    }

    assert inspect_ollama_tags(payload, "qwen3.5:9b-q4_K_M") == "installed"
    assert inspect_ollama_tags(payload, "qwen3.5:9b") == "model_missing"


def test_native_qdrant_preflight_accepts_default_and_custom_loopback_ports() -> None:
    assert native_qdrant_endpoint("http://127.0.0.1") == ("127.0.0.1", 6333)
    assert native_qdrant_endpoint("http://localhost:46320/") == ("127.0.0.1", 46320)
    assert native_qdrant_endpoint("http://[::1]:46322") == ("::1", 46322)


def test_native_qdrant_preflight_rejects_remote_endpoints() -> None:
    with pytest.raises(ValueError, match="QDRANT_URL.*local HTTP"):
        native_qdrant_endpoint("http://example.test:46324")
