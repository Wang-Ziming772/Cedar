"""Application configuration via pydantic-settings.

All environment variables validated at startup — fail fast, never guess defaults.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.model_types import DeepSeekReasoningEffort

SUPPORTED_DEEPSEEK_MODELS = frozenset({"deepseek-flash"})


def _resolve_data_dir(v: str) -> Path:
    path = Path(v)
    if not path.is_absolute():
        path = Path(os.getcwd()) / path
    return path.resolve()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
    )

    # Application
    app_env: Literal["development", "production"] = "development"
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    proxy_http_port: int = 8080
    proxy_https_port: int = 443
    caddy_site_address: str = ":80"
    public_origin: str = "http://127.0.0.1:8080"
    verification_enabled: bool = True
    verification_partition_ids: str = ""
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    data_dir: str = "./data"
    database_url: str = "sqlite+aiosqlite:///./data/app.db"
    sqlite_busy_timeout_seconds: int = Field(default=30, ge=1, le=300)

    # Durable background jobs
    job_poll_interval_seconds: float = Field(default=1.0, ge=0.1, le=60.0)
    job_max_attempts: int = Field(default=5, ge=1, le=20)
    job_retry_base_seconds: float = Field(default=2.0, ge=0.1, le=300.0)
    job_retry_max_seconds: float = Field(default=60.0, ge=0.1, le=3600.0)
    job_lease_seconds: float = Field(default=300.0, ge=10.0, le=3600.0)

    # Auth
    auth_token_pepper: SecretStr = Field(min_length=32)
    auth_session_ttl_hours: int = Field(default=12, ge=1, le=24)
    auth_password_min_length: int = Field(default=12, ge=12)
    auth_login_max_attempts: int = 5
    auth_login_window_minutes: int = 15
    auth_session_cookie_name: str = "folio_session"
    auth_csrf_cookie_name: str = "folio_csrf"
    auth_cookie_secure: bool = False
    auth_cookie_samesite: Literal["strict", "lax", "none"] = "strict"
    trusted_origins: str = "http://127.0.0.1:8080"
    initial_admin_username: str = ""
    initial_admin_password: SecretStr = SecretStr("")

    # Qdrant
    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_api_key: str = ""
    qdrant_collection_prefix: str = "agentic_rag"

    # DeepSeek
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_api_key: SecretStr = Field(min_length=1)
    deepseek_model: str = "deepseek-flash"
    deepseek_reasoning_effort: DeepSeekReasoningEffort = "max"
    deepseek_max_tokens: int = Field(default=8192, ge=512, le=384000)
    deepseek_connect_timeout_seconds: float = 10.0
    deepseek_read_timeout_seconds: float = 300.0
    deepseek_write_timeout_seconds: float = Field(default=60.0, ge=1.0, le=300.0)
    deepseek_pool_timeout_seconds: float = Field(default=10.0, ge=1.0, le=120.0)
    deepseek_stage_timeout_seconds: float = Field(default=30.0, ge=10.0, le=120.0)
    # Optional for compatibility with existing installations tuned via STAGE_TIMEOUT.
    deepseek_first_delta_timeout_seconds: float | None = Field(default=None, ge=1, le=300)
    deepseek_stream_idle_timeout_seconds: float = Field(default=45, ge=1, le=300)
    deepseek_generation_timeout_seconds: float = Field(default=240, ge=5, le=1800)
    deepseek_max_retries: int = Field(default=2, ge=0, le=5)
    deepseek_retry_base_delay_seconds: float = Field(default=0.5, ge=0.0, le=10.0)
    deepseek_retry_max_delay_seconds: float = Field(default=4.0, ge=0.0, le=60.0)
    deepseek_non_thinking_temperature: float = Field(default=0.1, ge=0.0, le=2.0)
    deepseek_user_id: str = "agentic-rag-local"

    # Local Ollama intent router. It is optional at runtime: failures fall back to
    # the existing DeepSeek/heuristic path so a local service outage cannot block chat.
    ollama_intent_router_enabled: bool = False
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen3.5:9b-q4_K_M"
    ollama_intent_timeout_seconds: float = Field(default=30.0, ge=1.0, le=120.0)
    ollama_intent_context_tokens: int = Field(default=4096, ge=512, le=32768)
    ollama_intent_max_tokens: int = Field(default=192, ge=64, le=512)
    ollama_intent_keep_alive: str = "5m"
    ollama_intent_temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    ollama_intent_history_messages: int = Field(default=8, ge=0, le=50)
    ollama_intent_history_chars_per_message: int = Field(default=1200, ge=100, le=8000)
    ollama_intent_max_document_names: int = Field(default=80, ge=1, le=1000)
    ollama_intent_document_name_chars: int = Field(default=240, ge=20, le=1000)

    # Optional inference endpoints. No weights are loaded by the Cedar process.
    embedding_provider: Literal["none", "openai_compatible"] = "none"
    embedding_base_url: str = ""
    embedding_api_key: SecretStr = SecretStr("")
    embedding_timeout_seconds: float = Field(default=30, gt=0, le=300)
    embedding_send_dimensions: bool = False
    embedding_model: str = Field(default="Qwen/Qwen3-Embedding-0.6B", min_length=1, max_length=200)
    embedding_dimension: int = Field(default=1024, gt=0)
    embedding_normalize: bool = True
    embedding_batch_size: int = Field(default=4, ge=1, le=64)
    embedding_query_instruction: str = Field(
        default=(
            "Given a technical documentation query, retrieve relevant passages "
            "that answer the query"
        ),
        min_length=1,
    )
    reranker_provider: Literal["none", "remote_api"] = "none"
    reranker_base_url: str = ""
    reranker_api_key: SecretStr = SecretStr("")
    reranker_timeout_seconds: float = Field(default=30, gt=0, le=300)
    reranker_model: str = Field(default="Qwen/Qwen3-Reranker-0.6B", min_length=1)
    reranker_batch_size: int = Field(default=8, ge=1, le=32)

    # Web Search
    web_search_enabled: bool = False
    web_search_provider: Literal["tavily"] = "tavily"
    tavily_api_key: SecretStr = SecretStr("")
    web_search_default_mode: Literal["documents", "fallback", "hybrid"] = "fallback"
    web_search_max_queries: int = Field(default=3, ge=1, le=3)
    web_search_max_results_per_query: int = 5
    web_search_max_pages: int = Field(default=8, ge=1, le=10)
    web_search_timeout_seconds: int = 15
    web_search_max_retries: int = Field(default=1, ge=0, le=2)
    web_search_cache_ttl_hours: int = 24
    web_page_max_bytes: int = 2_097_152
    web_content_max_chars: int = 50_000
    web_fetch_max_redirects: int = Field(default=3, ge=0, le=10)
    web_fetch_connect_timeout_seconds: float = Field(default=10.0, ge=1.0, le=120.0)
    web_fetch_max_connections: int = Field(default=1, ge=1, le=20)
    web_scoring_chunk_chars: int = Field(default=2000, ge=200, le=20_000)
    web_relevance_provider_score_threshold: float = Field(
        default=0.45, ge=0.0, le=1.0
    )
    web_evidence_floor: int = Field(default=2, ge=0, le=10)

    # Document processing
    max_upload_mb: int = 50
    chunk_size: int = 800
    chunk_overlap: int = 120
    min_chunk_chars: int = Field(default=20, ge=1, le=1000)
    qdrant_upsert_batch_size: int = Field(default=64, ge=1, le=1000)
    retrieval_top_k: int = Field(default=16, ge=1, le=256)
    comparison_retrieval_top_k: int = Field(default=24, ge=12, le=64)
    document_wide_retrieval_top_k: int = Field(default=96, ge=16, le=256)
    rerank_top_n: int = Field(default=8, ge=1, le=30)
    retrieval_rrf_k: int = Field(default=60, ge=1, le=1000)
    rerank_excerpt_chars: int = Field(default=500, ge=100, le=5000, exclude=True)
    # Accepted in existing .env files so a search upgrade does not block startup.
    bm25_cache_max_entries: int = Field(default=32, ge=1, le=1000, exclude=True)
    max_retrieval_rounds: int = Field(default=3, ge=1, le=5)
    max_rewrites: int = 2
    max_context_tokens: int = 12_000
    detailed_max_context_tokens: int = Field(default=24_000, ge=1_024, le=128_000)
    detailed_max_chunks_per_document: int = Field(default=12, ge=4, le=64)
    summary_max_context_tokens: int = Field(default=64_000, ge=1_024, le=128_000)
    summary_max_chunks_per_document: int = Field(default=64, ge=4, le=128)
    token_estimate_safety_factor: float = Field(default=1.25, ge=1.0, le=3.0)
    max_chunks_per_document: int = Field(default=4, ge=1, le=64)
    max_chunks_per_webpage: int = Field(default=2, ge=1, le=32)
    max_chunks_per_web_domain: int = Field(default=3, ge=1, le=64)
    hybrid_min_document_token_ratio: float = Field(default=0.5, ge=0.0, le=1.0)
    max_answer_tokens: int = 4_096
    request_timeout_seconds: int = 300

    # Agent node budgets and conversation context
    # Stage D release gate. Set false to return to the v1.1.1-compatible
    # routing path without rebuilding documents or indexes.
    agent_mode_strategy_v2_enabled: bool = True
    research_executor: Literal["workflow", "react"] = "react"
    conversation_history_messages: int = Field(default=20, ge=0, le=100)
    agent_history_messages: int = Field(default=10, ge=0, le=50)
    agent_max_document_names: int = Field(default=40, ge=1, le=1000)
    agent_document_name_chars: int = Field(default=240, ge=20, le=1000)
    agent_intent_max_tokens: int = Field(default=1024, ge=128, le=8192)
    agent_query_plan_max_tokens: int = Field(default=1024, ge=128, le=8192)
    agent_coverage_max_queries: int = Field(default=8, ge=1, le=12)
    agent_coverage_min_evidence: int = Field(default=6, ge=1, le=32)
    agent_evidence_grade_max_tokens: int = Field(default=2048, ge=128, le=16_384)
    agent_merge_grade_max_tokens: int = Field(default=4096, ge=128, le=16_384)
    agent_citation_max_tokens: int = Field(default=2048, ge=128, le=16_384)
    agent_chitchat_max_tokens: int = Field(default=512, ge=128, le=4096)
    agent_standard_fallback_max_tokens: int = Field(default=1024, ge=128, le=8192)

    # Server-sent event transport
    sse_keep_alive_interval_seconds: float = Field(default=5.0, ge=0.5, le=60.0)
    sse_progress_poll_interval_seconds: float = Field(default=1.0, ge=0.05, le=10.0)

    @property
    def writable_verification_partitions(self) -> frozenset[str] | None:
        """None allows every partition. An empty set keeps all reports read-only."""
        if not self.verification_enabled:
            return frozenset()
        selected = frozenset(
            part.strip() for part in self.verification_partition_ids.split(",") if part.strip()
        )
        if "*" in selected or (not selected and self.app_env == "development"):
            return None
        return selected

    @field_validator("embedding_base_url", "reranker_base_url")
    @classmethod
    def _inference_endpoint(cls, v: str) -> str:
        base = v.strip().rstrip("/")
        if not base:
            return ""
        parsed = urlsplit(base)
        if (
            not parsed.hostname
            or parsed.scheme not in ("http", "https")
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.port == 0
            or "\\" in base
            or any(c.isspace() for c in base)
        ):
            raise ValueError("Use an HTTP(S) API base URL without credentials, query or fragment")
        if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "::1", "localhost"}:
            raise ValueError("Use HTTPS for a non-loopback inference endpoint")
        return base

    @field_validator("deepseek_base_url")
    @classmethod
    def _validate_base_url(cls, v: str) -> str:
        if v != "https://api.deepseek.com":
            raise ValueError("DEEPSEEK_BASE_URL must be https://api.deepseek.com")
        return v

    @field_validator("ollama_base_url")
    @classmethod
    def _validate_ollama_base_url(cls, v: str) -> str:
        normalized = v.rstrip("/")
        if not normalized.startswith(("http://", "https://")):
            raise ValueError("OLLAMA_BASE_URL must start with http:// or https://")
        return normalized

    @field_validator("deepseek_model")
    @classmethod
    def _validate_model(cls, v: str) -> str:
        if v not in SUPPORTED_DEEPSEEK_MODELS:
            allowed = ", ".join(sorted(SUPPORTED_DEEPSEEK_MODELS))
            raise ValueError(f"DEEPSEEK_MODEL must be one of: {allowed}")
        return v

    @field_validator("deepseek_user_id")
    @classmethod
    def _validate_user_id(cls, v: str) -> str:
        import re

        if not re.match(r"^[a-zA-Z0-9\-_]+$", v):
            raise ValueError("DEEPSEEK_USER_ID must match [a-zA-Z0-9\\-_]+")
        if len(v) > 512:
            raise ValueError("DEEPSEEK_USER_ID max 512 characters")
        return v

    @field_validator("trusted_origins")
    @classmethod
    def _validate_origins(cls, v: str) -> str:
        if v == "*":
            raise ValueError("TRUSTED_ORIGINS must be explicit, not '*'")
        return v

    @field_validator("data_dir")
    @classmethod
    def _resolve_path(cls, v: str) -> str:
        return str(_resolve_data_dir(v))

    @model_validator(mode="after")
    def _validate_consistency(self) -> Settings:
        if self.embedding_provider != "none" and not self.embedding_base_url:
            raise ValueError("EMBEDDING_BASE_URL is required for the embedding service")
        if self.reranker_provider != "none" and not self.reranker_base_url:
            raise ValueError("RERANKER_BASE_URL is required for the reranking service")
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("CHUNK_OVERLAP must be < CHUNK_SIZE")
        if self.job_retry_base_seconds > self.job_retry_max_seconds:
            raise ValueError(
                "JOB_RETRY_BASE_SECONDS must be <= JOB_RETRY_MAX_SECONDS"
            )
        if self.min_chunk_chars > self.chunk_size:
            raise ValueError("MIN_CHUNK_CHARS must be <= CHUNK_SIZE")
        if self.rerank_top_n > self.retrieval_top_k:
            raise ValueError("RERANK_TOP_N must be <= RETRIEVAL_TOP_K")
        if self.comparison_retrieval_top_k < self.retrieval_top_k:
            raise ValueError(
                "COMPARISON_RETRIEVAL_TOP_K must be >= RETRIEVAL_TOP_K"
            )
        if self.document_wide_retrieval_top_k < max(
            self.comparison_retrieval_top_k,
            self.summary_max_chunks_per_document,
        ):
            raise ValueError(
                "DOCUMENT_WIDE_RETRIEVAL_TOP_K must be >= "
                "COMPARISON_RETRIEVAL_TOP_K and SUMMARY_MAX_CHUNKS_PER_DOCUMENT"
            )
        if self.detailed_max_context_tokens < self.max_context_tokens:
            raise ValueError(
                "DETAILED_MAX_CONTEXT_TOKENS must be >= MAX_CONTEXT_TOKENS"
            )
        if self.summary_max_context_tokens < self.detailed_max_context_tokens:
            raise ValueError(
                "SUMMARY_MAX_CONTEXT_TOKENS must be >= DETAILED_MAX_CONTEXT_TOKENS"
            )
        if self.summary_max_chunks_per_document < self.detailed_max_chunks_per_document:
            raise ValueError(
                "SUMMARY_MAX_CHUNKS_PER_DOCUMENT must be >= "
                "DETAILED_MAX_CHUNKS_PER_DOCUMENT"
            )
        if self.max_answer_tokens > self.deepseek_max_tokens:
            raise ValueError("MAX_ANSWER_TOKENS must be <= DEEPSEEK_MAX_TOKENS")
        if self.deepseek_retry_base_delay_seconds > self.deepseek_retry_max_delay_seconds:
            raise ValueError(
                "DEEPSEEK_RETRY_BASE_DELAY_SECONDS must be <= "
                "DEEPSEEK_RETRY_MAX_DELAY_SECONDS"
            )
        if self.sse_progress_poll_interval_seconds > self.sse_keep_alive_interval_seconds:
            raise ValueError(
                "SSE_PROGRESS_POLL_INTERVAL_SECONDS must be <= "
                "SSE_KEEP_ALIVE_INTERVAL_SECONDS"
            )
        if self.web_search_enabled and not self.tavily_api_key.get_secret_value():
            raise ValueError("TAVILY_API_KEY required when web search enabled")
        if not self.auth_token_pepper.get_secret_value():
            raise ValueError("AUTH_TOKEN_PEPPER must be set")
        has_initial_username = bool(self.initial_admin_username.strip())
        has_initial_password = bool(self.initial_admin_password.get_secret_value())
        if has_initial_username != has_initial_password:
            raise ValueError(
                "INITIAL_ADMIN_USERNAME and INITIAL_ADMIN_PASSWORD must be set together"
            )
        if (
            has_initial_password
            and len(self.initial_admin_password.get_secret_value())
            < self.auth_password_min_length
        ):
            raise ValueError("INITIAL_ADMIN_PASSWORD is shorter than AUTH_PASSWORD_MIN_LENGTH")
        if not self.deepseek_api_key.get_secret_value():
            raise ValueError("DEEPSEEK_API_KEY must be set")
        if self.app_env == "production":
            if not self.public_origin.startswith("https://"):
                raise ValueError("PUBLIC_ORIGIN must be HTTPS in production")
            if not self.auth_cookie_secure:
                raise ValueError("AUTH_COOKIE_SECURE must be true in production")
        return self

    @property
    def trusted_origins_list(self) -> list[str]:
        return [o.strip() for o in self.trusted_origins.split(",") if o.strip()]

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir)

    @property
    def files_path(self) -> Path:
        return self.data_path / "files"

    @property
    def desktop_frontend_dir(self) -> Path:
        """Compiled React/TypeScript desktop bundle served under /desktop/."""
        local_candidate = _resolve_data_dir("./desktop/dist")
        if local_candidate.exists():
            return local_candidate
        return (Path(__file__).resolve().parents[2] / "desktop" / "dist").resolve()

    @property
    def fts_path(self) -> Path:
        return self.data_path / "search-fts5.sqlite3"

    @property
    def is_development(self) -> bool:
        return self.app_env == "development"


def load_settings(program: Path, env_file: Path) -> Settings:
    """Honor the recovery package even when the workspace lives elsewhere."""
    resolved = Settings(_env_file=env_file)  # type: ignore[call-arg]
    if any(
        (directory / ".cedar-verification-readonly").is_file()
        for directory in (program, env_file.resolve().parent)
    ):
        resolved.verification_enabled = False
    return resolved


settings = load_settings(
    Path(__file__).resolve().parents[2], Path(os.getenv("CEDAR_ENV_FILE", ".env"))
)
