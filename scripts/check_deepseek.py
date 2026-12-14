#!/usr/bin/env python3
"""Verify DeepSeek API key, model ID, and connectivity.

Sends a minimal request (≤32 output tokens) for manual verification.
Usage: uv run python scripts/check_deepseek.py
"""

import asyncio
import sys

sys.path.insert(0, ".")

from openai import AsyncOpenAI

from app.core.config import settings


async def check() -> None:
    print("DeepSeek API 连通性检查...")
    print(f"  Base URL: {settings.deepseek_base_url}")
    print(f"  Model:    {settings.deepseek_model}")
    print()

    client = AsyncOpenAI(
        api_key=settings.deepseek_api_key.get_secret_value(),
        base_url=settings.deepseek_base_url,
        max_retries=0,
    )

    try:
        response = await client.chat.completions.create(
            model=settings.deepseek_model,
            messages=[
                {"role": "user", "content": "Say OK"},
            ],
            max_tokens=32,
            reasoning_effort=settings.deepseek_reasoning_effort,  # type: ignore[arg-type]
            extra_body={
                "thinking": {"type": "enabled"},
                "user_id": settings.deepseek_user_id,
            },
        )
        content = response.choices[0].message.content
        print("✓ 连接成功！")
        print(f"  回复: {content}")
        print(f"  模型: {response.model}")
        print(f"  Usage: {response.usage}")
    except Exception as e:
        print(f"✗ 连接失败: {e}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(check())
