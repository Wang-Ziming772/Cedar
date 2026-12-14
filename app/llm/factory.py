"""LLMFactory singleton — lazy accessors for reasoning and fast model instances.

- reasoning_model: thinking=enabled for user-facing answer generation.
- fast_model: thinking=disabled for routing, tool selection, and structured evaluation.
"""

from __future__ import annotations

from threading import Lock
from typing import TYPE_CHECKING

import httpx

from app.core.config import settings
from app.llm.ollama import OllamaIntentRouter

if TYPE_CHECKING:
    from langchain_openai import ChatOpenAI


def build_deepseek(
    *, thinking: bool, http_async_client: httpx.AsyncClient | None = None
) -> ChatOpenAI:
    # langchain_openai imports PyTorch through its optional tokenizer.
    from app.llm.deepseek import build_deepseek as build_client

    return build_client(thinking=thinking, http_async_client=http_async_client)


class LLMFactory:
    """Singleton that lazily creates and caches reasoning and fast model instances.

    Both models are thread-safe through a class-level lock.
    """

    _instance: LLMFactory | None = None
    _lock: Lock = Lock()

    def __init__(self) -> None:
        self._client_lock = Lock()
        self._reasoning_model: ChatOpenAI | None = None
        self._fast_model: ChatOpenAI | None = None
        self._intent_router: OllamaIntentRouter | None = None

    @classmethod
    def get_instance(cls) -> LLMFactory:
        """Return the singleton factory instance (thread-safe)."""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    # ── Public accessors ────────────────────────────────────────────

    @property
    def reasoning_model(self) -> ChatOpenAI:
        """DeepSeek with thinking enabled for chat answers and follow-ups."""
        with self._client_lock:
            if self._reasoning_model is None:
                self._reasoning_model = build_deepseek(thinking=True)
        return self._reasoning_model

    @property
    def fast_model(self) -> ChatOpenAI:
        """DeepSeek with thinking=disabled for deterministic classification/generation.

        Used by latency-sensitive routing, retrieval planning, and grading.
        """
        with self._client_lock:
            if self._fast_model is None:
                self._fast_model = build_deepseek(thinking=False)
        return self._fast_model

    @property
    def intent_router(self) -> OllamaIntentRouter | None:
        """Optional local Ollama router; request-time failures use the DeepSeek fallback."""
        if not settings.ollama_intent_router_enabled:
            return None
        if self._intent_router is None:
            self._intent_router = OllamaIntentRouter()
        return self._intent_router
