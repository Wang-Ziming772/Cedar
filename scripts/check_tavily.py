#!/usr/bin/env python3
"""Verify Tavily API key and connectivity.

Usage: uv run python scripts/check_tavily.py
"""

import asyncio
import sys

sys.path.insert(0, ".")

from app.core.config import settings


async def check() -> None:
    print("Tavily API 连通性检查...")
    print()

    from tavily import AsyncTavilyClient

    client = AsyncTavilyClient(api_key=settings.tavily_api_key.get_secret_value())

    try:
        payload = await client.search(
            query="test connectivity",
            search_depth="basic",
            max_results=1,
            include_answer=False,
            include_raw_content=False,
        )
        results = payload.get("results", [])
        print("✓ 连接成功！")
        print(f"  返回结果数: {len(results)}")
    except Exception as e:
        print(f"✗ 连接失败: {e}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(check())
