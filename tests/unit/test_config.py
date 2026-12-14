"""Unit tests for configuration validation."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


def _make_isolated_settings(**overrides):
    """Build settings without reading the developer's real .env file."""
    from app.core.config import Settings

    values = {
        "auth_token_pepper": "mock" * 9,
        "deepseek_api_key": "test-deepseek-key",
        "web_search_enabled": False,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


@pytest.mark.parametrize("marker", ["program", "profile", "neither"])
def test_readonly_workbench_is_preserved_with_an_external_profile(monkeypatch, tmp_path, marker):
    from app.core.config import load_settings

    program = tmp_path / "program"
    profile = tmp_path / "profile"
    program.mkdir()
    profile.mkdir()
    env = profile / ".env"
    env.write_text(
        f"AUTH_TOKEN_PEPPER={'mock' * 9}\n"
        "DEEPSEEK_API_KEY=offline\nWEB_SEARCH_ENABLED=false\n"
        "VERIFICATION_ENABLED=true\nVERIFICATION_PARTITION_IDS=*\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VERIFICATION_ENABLED", "true")
    monkeypatch.setenv("VERIFICATION_PARTITION_IDS", "*")
    if marker != "neither":
        (tmp_path / marker / ".cedar-verification-readonly").write_text("readonly\n", "utf-8")
    loaded = load_settings(program, env)
    assert loaded.verification_enabled is (marker == "neither")
    assert loaded.writable_verification_partitions == (None if marker == "neither" else frozenset())


class TestSettingsValidation:
    """Test that Settings validates configuration correctly."""

    def test_chunk_overlap_must_be_less_than_chunk_size(self):
        """CHUNK_OVERLAP < CHUNK_SIZE must hold."""
        os.environ["CHUNK_SIZE"] = "500"
        os.environ["CHUNK_OVERLAP"] = "600"

        with pytest.raises(ValueError):
            from app.core.config import Settings
            Settings()  # type: ignore[call-arg]

        # Reset
        os.environ.pop("CHUNK_SIZE", None)
        os.environ.pop("CHUNK_OVERLAP", None)

    def test_rerank_top_n_must_be_lte_retrieval_top_k(self):
        """RERANK_TOP_N <= RETRIEVAL_TOP_K must hold."""
        os.environ["RETRIEVAL_TOP_K"] = "6"
        os.environ["RERANK_TOP_N"] = "12"

        with pytest.raises(ValueError):
            from app.core.config import Settings
            Settings()  # type: ignore[call-arg]

        os.environ.pop("RETRIEVAL_TOP_K", None)
        os.environ.pop("RERANK_TOP_N", None)

    def test_deepseek_model_defaults_to_flash(self):
        """Every DeepSeek request uses the same Flash model by default."""
        assert _make_isolated_settings().deepseek_model == "deepseek-flash"
        assert _make_isolated_settings().deepseek_reasoning_effort == "max"

    def test_mode_strategy_v2_defaults_enabled_for_stage_d(self):
        """The completed Stage D strategy is the release default."""
        assert _make_isolated_settings().agent_mode_strategy_v2_enabled is True

    def test_mode_strategy_v2_accepts_explicit_legacy_fallback(self):
        """Operators can retain the previous strategy for immediate recovery."""
        configured = _make_isolated_settings(agent_mode_strategy_v2_enabled=False)

        assert configured.agent_mode_strategy_v2_enabled is False

    def test_supported_deepseek_model_is_accepted(self):
        """The single configured Flash model is accepted."""
        configured = _make_isolated_settings(deepseek_model="deepseek-flash")
        assert configured.deepseek_model == "deepseek-flash"

    @pytest.mark.parametrize("model", ["deepseek-v4-flash", "deepseek-v4-pro"])
    def test_legacy_deepseek_models_are_rejected(self, model):
        """Legacy model tiers cannot route requests away from Flash."""
        with pytest.raises(ValueError, match="deepseek-flash"):
            _make_isolated_settings(deepseek_model=model)

    def test_non_whitelisted_deepseek_model_is_rejected(self):
        """A typo or non-DeepSeek model must fail at startup."""
        with pytest.raises(ValueError, match="deepseek-flash"):
            _make_isolated_settings(deepseek_model="gpt-4")

    def test_deepseek_base_url_must_be_official(self):
        """DEEPSEEK_BASE_URL must be the official API endpoint."""
        os.environ["DEEPSEEK_BASE_URL"] = "https://api.openai.com"

        with pytest.raises(ValueError, match="api.deepseek.com"):
            from app.core.config import Settings
            Settings()  # type: ignore[call-arg]

        os.environ.pop("DEEPSEEK_BASE_URL", None)

    def test_ollama_base_url_requires_http_scheme(self):
        os.environ["OLLAMA_BASE_URL"] = "127.0.0.1:11434"

        with pytest.raises(ValueError, match="OLLAMA_BASE_URL"):
            from app.core.config import Settings
            Settings()  # type: ignore[call-arg]

        os.environ.pop("OLLAMA_BASE_URL", None)

    def test_unknown_embedding_provider_is_rejected(self, monkeypatch):
        from app.core.config import Settings

        monkeypatch.setenv("EMBEDDING_PROVIDER", "unknown")
        with pytest.raises(ValueError, match="openai_compatible"):
            Settings(_env_file=None)

    def test_embedding_model_and_dimension_are_configurable(self, monkeypatch):
        from app.core.config import Settings

        monkeypatch.setenv("EMBEDDING_MODEL", "Qwen/Qwen3-Embedding-0.6B")
        monkeypatch.setenv("EMBEDDING_DIMENSION", "512")
        config = Settings()
        assert config.embedding_model == "Qwen/Qwen3-Embedding-0.6B"
        assert config.embedding_dimension == 512
        monkeypatch.setenv("EMBEDDING_DIMENSION", "0")
        with pytest.raises(ValueError, match="embedding_dimension"):
            Settings()

    def test_trusted_origins_cannot_be_wildcard(self):
        """TRUSTED_ORIGINS must be explicit, not '*'."""
        os.environ["TRUSTED_ORIGINS"] = "*"

        with pytest.raises(ValueError, match="explicit"):
            from app.core.config import Settings
            Settings()  # type: ignore[call-arg]

        os.environ.pop("TRUSTED_ORIGINS", None)

    def test_retrieval_round_in_range(self):
        """MAX_RETRIEVAL_ROUNDS must be 1-5."""
        os.environ["MAX_RETRIEVAL_ROUNDS"] = "10"


        with pytest.raises(ValueError):
            from app.core.config import Settings
            Settings()  # type: ignore[call-arg]

        os.environ.pop("MAX_RETRIEVAL_ROUNDS", None)

    def test_retry_delay_bounds_must_be_ordered(self, monkeypatch):
        monkeypatch.setenv("DEEPSEEK_RETRY_BASE_DELAY_SECONDS", "5")
        monkeypatch.setenv("DEEPSEEK_RETRY_MAX_DELAY_SECONDS", "1")

        with pytest.raises(ValueError, match="RETRY_BASE_DELAY"):
            from app.core.config import Settings
            Settings()  # type: ignore[call-arg]

    def test_sse_poll_interval_cannot_exceed_keep_alive(self, monkeypatch):
        monkeypatch.setenv("SSE_PROGRESS_POLL_INTERVAL_SECONDS", "6")
        monkeypatch.setenv("SSE_KEEP_ALIVE_INTERVAL_SECONDS", "5")

        with pytest.raises(ValueError, match="SSE_PROGRESS_POLL"):
            from app.core.config import Settings
            Settings()  # type: ignore[call-arg]

    def test_document_wide_candidates_cover_final_summary_cap(self, monkeypatch):
        monkeypatch.setenv("DOCUMENT_WIDE_RETRIEVAL_TOP_K", "32")
        monkeypatch.setenv("SUMMARY_MAX_CHUNKS_PER_DOCUMENT", "64")

        with pytest.raises(ValueError, match="DOCUMENT_WIDE_RETRIEVAL_TOP_K"):
            from app.core.config import Settings
            Settings()  # type: ignore[call-arg]

    def test_desktop_bundle_location(self):
        from app.core.config import settings

        assert settings.desktop_frontend_dir.parts[-2:] == ("desktop", "dist")

    def test_env_example_covers_every_settings_field(self):
        from app.core.config import Settings

        env_example = Path(__file__).parents[2] / ".env.example"
        example_keys = {
            line.split("=", 1)[0].strip().lower()
            for line in env_example.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#") and "=" in line
        }

        assert example_keys == {
            name for name, field in Settings.model_fields.items() if not field.exclude
        }

    def test_configuration_guide_mentions_every_settings_field(self):
        from app.core.config import Settings

        guide = Path(__file__).parents[2] / "CONFIGURATION.md"
        guide_text = guide.read_text(encoding="utf-8")
        missing = {
            field_name.upper()
            for field_name in Settings.model_fields
            if f"`{field_name.upper()}`" not in guide_text
        }

        assert missing == set()
