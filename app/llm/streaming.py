"""Native text streaming helpers for answer-generation model calls."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from langchain_core.messages import BaseMessage

from app.core.config import settings
from app.core.errors import ModelContentFilteredError, ModelOutputTruncatedError
from app.core.model_types import DeepSeekReasoningEffort
from app.llm.retry import _is_transient_llm_error

if TYPE_CHECKING:
    from langchain_openai import ChatOpenAI


class AnswerTimeoutError(TimeoutError):
    """A local deadline with a stable, non-sensitive public phase."""

    def __init__(self, phase: str) -> None:
        self.phase = phase
        super().__init__(f"Answer timed out ({phase}).")


@dataclass
class AnswerStream:
    sink: Callable[[str, str], None] | None
    reasoning_effort: DeepSeekReasoningEffort | None = None
    reasoning: list[str] = field(default_factory=list)
    emitted: bool = False
    generation_start: float | None = None
    first_delta_ms: int | None = None
    first_answer_ms: int | None = None


_stream: ContextVar[AnswerStream | None] = ContextVar("answer_stream", default=None)


@contextmanager
def answer_stream(
    sink: Callable[[str, str], None] | None = None,
    *,
    reasoning_effort: DeepSeekReasoningEffort | None = None,
) -> Iterator[None]:
    """Share one run's output buffer and answer options across its graph tasks."""
    token = _stream.set(AnswerStream(sink, reasoning_effort))
    try:
        yield
    finally:
        _stream.reset(token)


def answer_output_started() -> bool:
    stream = _stream.get()
    return bool(stream and stream.emitted)


def generation_timings() -> dict[str, int]:
    stream = _stream.get()
    if stream is None:
        return {}
    return {
        key: value
        for key, value in {
            "first_delta_ms": stream.first_delta_ms,
            "first_answer_ms": stream.first_answer_ms,
        }.items()
        if value is not None
    }


def collected_reasoning() -> str | None:
    stream = _stream.get()
    return "".join(stream.reasoning) if stream and stream.reasoning else None


def publish_answer_chunk(text: str, *, reasoning: bool = False) -> None:
    """Keep model reasoning separate from Markdown, citations and conversation context."""
    stream = _stream.get()
    if not text or stream is None:
        return
    stream.emitted = True
    if reasoning:
        stream.reasoning.append(text)
    if stream.sink is not None:
        stream.sink("reasoning" if reasoning else "token", text)


def _chunk_text(chunk: BaseMessage) -> str:
    content = chunk.content
    if isinstance(content, str):
        return content
    return "".join(
        block if isinstance(block, str) else block["text"]
        for block in content
        if isinstance(block, str)
        or (block.get("type") == "text" and isinstance(block.get("text"), str))
    )


async def stream_text_with_retry(
    model: ChatOpenAI,
    messages: list[BaseMessage],
    *,
    max_tokens: int,
) -> AsyncGenerator[str, None]:
    """Yield provider-native text deltas with a bounded, safe retry policy.

    A transient failure may be retried only before the first visible text delta. Once
    text has been emitted, retrying would duplicate or fork the answer shown to the user.
    Cancellation propagates directly into LangChain's provider stream.
    """
    options: dict[str, int | DeepSeekReasoningEffort] = {"max_tokens": max_tokens}
    stream = _stream.get()
    if stream is not None and stream.reasoning_effort is not None:
        options["reasoning_effort"] = stream.reasoning_effort
    runnable: Any = model.bind(**options)
    from app.verification.policy import check_legacy_outbound

    clock = asyncio.get_running_loop().time
    activity = stream or AnswerStream(None)
    if activity.generation_start is None:
        activity.generation_start = clock()
    total_deadline = activity.generation_start + settings.deepseek_generation_timeout_seconds
    next_deadline = clock() + (
        settings.deepseek_first_delta_timeout_seconds or settings.deepseek_stage_timeout_seconds
    )
    exhausted = object()
    attempt = 0
    emitted = False
    while True:
        phase = "first_delta"
        timer = asyncio.timeout_at(min(next_deadline, total_deadline))
        try:
            async with timer:
                await check_legacy_outbound("model")
            provider = aiter(runnable.astream(messages))
            try:
                while True:
                    phase = "idle" if emitted else "first_delta"
                    # Don't keep a cancellation timer armed while yielding to the consumer.
                    deadline = min(next_deadline, total_deadline)
                    if clock() >= deadline:
                        raise AnswerTimeoutError(
                            "generation" if deadline == total_deadline else phase
                        )
                    timer = asyncio.timeout_at(deadline)
                    async with timer:
                        chunk = await anext(provider, exhausted)
                    if chunk is exhausted:
                        return
                    if not isinstance(chunk, BaseMessage):
                        continue
                    reasoning = chunk.additional_kwargs.get("reasoning_content")
                    text = _chunk_text(chunk)
                    if text or (isinstance(reasoning, str) and reasoning):
                        now = clock()
                        elapsed = int(1000 * (now - activity.generation_start))
                        if activity.first_delta_ms is None:
                            activity.first_delta_ms = elapsed
                        if text and activity.first_answer_ms is None:
                            activity.first_answer_ms = elapsed
                        next_deadline = now + settings.deepseek_stream_idle_timeout_seconds
                        emitted = True
                    if isinstance(reasoning, str) and reasoning:
                        publish_answer_chunk(reasoning, reasoning=True)
                    finish_reason = chunk.response_metadata.get("finish_reason")
                    if finish_reason == "length":
                        raise ModelOutputTruncatedError(
                            "Model output truncated (finish_reason=length).",
                            details={"finish_reason": finish_reason},
                        )
                    if finish_reason == "content_filter":
                        raise ModelContentFilteredError(
                            "Model output content filtered.",
                            details={"finish_reason": finish_reason},
                        )
                    if text:
                        yield text
            finally:
                if close := getattr(provider, "aclose", None):
                    await close()
        except asyncio.CancelledError:
            raise
        except TimeoutError as exc:
            if timer.expired():
                raise AnswerTimeoutError(
                    "generation" if total_deadline <= next_deadline else phase
                ) from exc
            raise
        except Exception as exc:
            if (
                emitted
                or attempt >= settings.deepseek_max_retries
                or not _is_transient_llm_error(exc)
            ):
                raise
            delay = min(
                settings.deepseek_retry_base_delay_seconds * (2**attempt),
                settings.deepseek_retry_max_delay_seconds,
            )
            if clock() + delay >= min(next_deadline, total_deadline):
                phase = "generation" if total_deadline <= next_deadline else "first_delta"
                raise AnswerTimeoutError(phase) from exc
            await asyncio.sleep(delay)
            attempt += 1
