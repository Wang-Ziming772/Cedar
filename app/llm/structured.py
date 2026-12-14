"""Structured output with retry — full pipeline per spec §11.2.

Steps:
 1. model.with_structured_output(schema, method="json_mode", include_raw=True)
    + model_kwargs with response_format={"type": "json_object"}
 2. Call with max_tokens
 3. Check finish_reason: "length" → ModelOutputTruncatedError (no retry),
    "content_filter" → ModelContentFilteredError
 4. If content is empty → retry ONCE with more explicit JSON instruction
 5. JSON decode + Pydantic model_validate(strict=True)
 6. If parse/validation fails → retry ONCE with correction hint
 7. Still fails → raise ModelOutputInvalidError
 8. Return (parsed_object, metadata with model_name/finish_reason/token_usage)
 9. Strip reasoning_content from all responses
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any, TypeVar

from langchain_core.messages import BaseMessage, HumanMessage
from pydantic import BaseModel

from app.core.config import settings
from app.core.errors import (
    ModelContentFilteredError,
    ModelOutputInvalidError,
    ModelOutputTruncatedError,
)
from app.llm.retry import ainvoke_with_transient_retry

if TYPE_CHECKING:
    from langchain_openai import ChatOpenAI


T = TypeVar("T", bound=BaseModel)


async def _invoke_with_stage_timeout(runnable: Any, messages: list[BaseMessage]) -> Any:
    """Bound one provider call so a slow socket cannot stall an agent stage."""
    return await asyncio.wait_for(
        ainvoke_with_transient_retry(runnable, messages),
        timeout=settings.deepseek_stage_timeout_seconds,
    )


def _strip_reasoning(message: BaseMessage | None) -> None:
    """Remove provider reasoning fields before inspecting model metadata."""
    if message is None:
        return
    message.additional_kwargs.pop("reasoning_content", None)
    message.response_metadata.pop("reasoning_content", None)


def _build_retry_messages(
    original: list[BaseMessage],
    hint: str,
    is_empty: bool,
) -> list[BaseMessage]:
    """Build retry messages appending a correction hint."""
    retry = list(original)
    if is_empty:
        retry.append(
            HumanMessage(
                content=(
                    "Your response was empty. You MUST return a valid JSON object "
                    f"that matches the required schema. {hint}"
                )
            )
        )
    else:
        retry.append(
            HumanMessage(
                content=(
                    "Your previous response was not parseable JSON or did not match the "
                    "required schema. Please fix the following issues and return ONLY "
                    f"valid JSON: {hint}"
                )
            )
        )
    return retry


def _extract_token_usage(message: BaseMessage | None) -> dict[str, int]:
    """Normalize LangChain/OpenAI token usage metadata."""
    if message is None:
        usage: dict[str, Any] = {}
    else:
        usage = dict(getattr(message, "usage_metadata", None) or {})
        if not usage:
            usage = dict(message.response_metadata.get("token_usage") or {})
    return {
        "input_tokens": int(usage.get("input_tokens", usage.get("prompt_tokens", 0)) or 0),
        "output_tokens": int(
            usage.get("output_tokens", usage.get("completion_tokens", 0)) or 0
        ),
        "total_tokens": int(usage.get("total_tokens", 0) or 0),
    }


def _message_content(message: BaseMessage | None) -> str:
    if message is None:
        return ""
    content = message.content
    if isinstance(content, str):
        return content
    return "".join(
        str(block.get("text", "")) if isinstance(block, dict) else str(block)
        for block in content
    )


def _unpack_response(response: Any, schema: type[T]) -> tuple[T | None, BaseMessage | None, str]:
    """Unpack LangChain's include_raw response envelope."""
    if not isinstance(response, dict):
        return None, None, f"Unexpected structured response type: {type(response).__name__}"

    raw = response.get("raw")
    message = raw if isinstance(raw, BaseMessage) else None
    _strip_reasoning(message)

    parsed = response.get("parsed")
    if isinstance(parsed, schema):
        return parsed, message, ""
    if parsed is not None:
        try:
            return schema.model_validate(parsed), message, ""
        except Exception as exc:
            return None, message, f"Validation error: {exc}"

    parsing_error = response.get("parsing_error")
    if parsing_error is not None:
        return None, message, f"Parsing error: {parsing_error}"
    return None, message, "Structured response did not contain a parsed value."


async def structured_output_with_retry(
    model: ChatOpenAI,
    schema: type[T],
    messages: list[BaseMessage],
    max_tokens: int,
) -> tuple[T, dict]:
    """Call the model for a structured output with a retry-on-failure pipeline.

    Args:
        model: The ChatOpenAI instance to use.
        schema: The Pydantic model class for the expected output.
        messages: The list of messages to send (system + user + history).
        max_tokens: Maximum tokens for this call (overrides model default).

    Returns:
        A tuple of (parsed Pydantic object, metadata dict).

    Raises:
        ModelOutputTruncatedError: finish_reason="length", no retry.
        ModelContentFilteredError: finish_reason="content_filter".
        ModelOutputInvalidError: output persistently unparseable after one retry.
    """
    structured_model = model.with_structured_output(
        schema,
        method="json_mode",
        include_raw=True,
    )

    # Bind model_kwargs for JSON mode explicitly
    kwargs: dict = {
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
    }

    structured_model_with_kwargs = structured_model.bind(**kwargs)

    start_time = time.monotonic()

    response = await _invoke_with_stage_timeout(structured_model_with_kwargs, messages)
    parsed_obj, raw_message, last_error = _unpack_response(response, schema)

    def _metadata(message: BaseMessage | None) -> tuple[str, str, dict[str, int]]:
        response_metadata = message.response_metadata if message is not None else {}
        return (
            str(response_metadata.get("finish_reason", "stop")),
            str(response_metadata.get("model_name", "")),
            _extract_token_usage(message),
        )

    finish_reason, model_name, token_usage = _metadata(raw_message)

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

    if parsed_obj is None:
        content = _message_content(raw_message)
        is_empty = not content.strip()
        hint = (
            "Please respond with a complete JSON object. Do not return empty content."
            if is_empty
            else last_error
        )
        retry_messages = _build_retry_messages(messages, hint, is_empty=is_empty)
        response = await _invoke_with_stage_timeout(
            structured_model_with_kwargs, retry_messages
        )
        parsed_obj, raw_message, last_error = _unpack_response(response, schema)
        finish_reason, model_name, token_usage = _metadata(raw_message)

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

    # Step 7: Still fails
    if parsed_obj is None:
        raise ModelOutputInvalidError(
            f"Model output persistently invalid after retry: {last_error}",
            details={"parse_error": last_error},
        )

    # Step 8: Build metadata
    elapsed_ms = int((time.monotonic() - start_time) * 1000)
    metadata: dict = {
        "model_name": model_name,
        "finish_reason": finish_reason,
        "token_usage": token_usage,
        "elapsed_ms": elapsed_ms,
    }

    return parsed_obj, metadata
