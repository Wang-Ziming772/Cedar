"""Build DeepSeek ChatOpenAI instance with thinking/non-thinking modes.

Full spec §7.3.1: DeepSeek via OpenAI-compatible endpoint.
- Common params: model, api_key, base_url, timeout, max_retries=0, max_tokens,
  extra_body with "thinking" object and user_id.
- Thinking mode: reasoning_effort, NO temperature/top_p/presence_penalty/frequency_penalty.
- Non-thinking mode: configurable low temperature, NO presence/frequency penalties.
"""

from __future__ import annotations

import httpx
from langchain_core.outputs import ChatGenerationChunk
from langchain_openai import ChatOpenAI

from app.core.config import settings


class DeepSeekChat(ChatOpenAI):
    """Preserve DeepSeek's reasoning delta during Chat Completions decoding."""

    def _convert_chunk_to_generation_chunk(
        self, chunk: dict, default_chunk_class: type, base_generation_info: dict | None,
    ) -> ChatGenerationChunk | None:
        result = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        choices = chunk.get("choices") or chunk.get("chunk", {}).get("choices")
        if result is not None and choices:
            reasoning = (choices[0].get("delta") or {}).get("reasoning_content")
            if isinstance(reasoning, str) and reasoning:
                result.message.additional_kwargs["reasoning_content"] = reasoning
        return result


def build_deepseek(
    *, thinking: bool, http_async_client: httpx.AsyncClient | None = None
) -> ChatOpenAI:
    """Create a ChatOpenAI instance configured for DeepSeek.

    App-level retry handles transient errors (max_retries=0 on the client).
    Max tokens set to the answer budget; callers may override via `bind()`.

    Args:
        thinking: If True, enable reasoning_effort and strip temperature/top_p/presence/freq.
                  If False, use the configured low temperature for fast responses.
    """
    timeout = httpx.Timeout(
        connect=settings.deepseek_connect_timeout_seconds,
        read=settings.deepseek_read_timeout_seconds,
        write=settings.deepseek_write_timeout_seconds,
        pool=settings.deepseek_pool_timeout_seconds,
    )

    extra_body: dict = {
        "thinking": {"type": "enabled" if thinking else "disabled"},
        "user_id": settings.deepseek_user_id,
    }

    # Base kwargs common to both modes
    kwargs: dict = {
        "model": settings.deepseek_model,
        "api_key": settings.deepseek_api_key.get_secret_value(),
        "base_url": settings.deepseek_base_url,
        "timeout": timeout,
        "max_retries": 0,  # App-level retry only
        "max_tokens": settings.deepseek_max_tokens,
        "extra_body": extra_body,
    }

    if thinking:
        # The official OpenAI-compatible contract exposes reasoning_effort as
        # a top-level parameter; only the thinking switch needs extra_body.
        kwargs["reasoning_effort"] = settings.deepseek_reasoning_effort
    else:
        # Non-thinking mode uses the low, configurable temperature only.
        kwargs["temperature"] = settings.deepseek_non_thinking_temperature

    if http_async_client is not None:
        kwargs["http_async_client"] = http_async_client

    return DeepSeekChat(**kwargs)
