"""Test fixtures: test app, test client, test DB, test Qdrant collection."""

from __future__ import annotations

import os
import tempfile
from collections.abc import AsyncGenerator
from datetime import UTC
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Override settings for testing before importing app modules
os.environ["APP_ENV"] = "development"
os.environ["CEDAR_ENV_FILE"] = os.devnull
# Hybrid-path tests inject fakes. No test should inherit a developer's inference profile.
os.environ["EMBEDDING_PROVIDER"] = "openai_compatible"
os.environ["EMBEDDING_BASE_URL"] = "http://127.0.0.1:1/v1"
os.environ["EMBEDDING_API_KEY"] = ""
os.environ["RERANKER_PROVIDER"] = "none"
os.environ["RERANKER_API_KEY"] = ""
os.environ["RERANKER_BASE_URL"] = ""
os.environ["WEB_SEARCH_ENABLED"] = "true"
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["AUTH_TOKEN_PEPPER"] = "test-pepper-" + "x" * 32
os.environ["DEEPSEEK_API_KEY"] = "offline-test-chat"
os.environ["DEEPSEEK_MODEL"] = "deepseek-flash"
os.environ["RESEARCH_EXECUTOR"] = "workflow"
os.environ["TAVILY_API_KEY"] = "offline-test-search"
os.environ["AUTH_COOKIE_SECURE"] = "false"
os.environ["EMBEDDING_DIMENSION"] = "1024"
os.environ["INITIAL_ADMIN_USERNAME"] = ""
os.environ["INITIAL_ADMIN_PASSWORD"] = ""


@pytest.fixture
async def test_db() -> AsyncGenerator[AsyncSession, None]:
    """Create an in-memory SQLite database for testing."""
    from app.db.base import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with session_factory() as session:
        yield session
        await session.rollback()

    await engine.dispose()


@pytest.fixture
def test_client(test_db) -> TestClient:
    """Create a FastAPI TestClient with test database."""
    from app.db.session import get_db
    from app.main import app

    async def override_get_db():
        yield test_db

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)
    yield client
    app.dependency_overrides.clear()


@pytest.fixture
def fake_llm():
    """Create a fake ChatOpenAI that returns deterministic responses."""
    mock = MagicMock()
    mock.model_name = "deepseek-flash"
    return mock


@pytest.fixture
def fake_embeddings():
    """Create fake embeddings that return random 1024-dim vectors."""
    import random
    mock = MagicMock()
    mock.embed_documents = MagicMock(return_value=[
        [random.random() for _ in range(1024)] for _ in range(10)
    ])
    mock.embed_query = MagicMock(return_value=[random.random() for _ in range(1024)])
    return mock


@pytest.fixture
def fake_tavily_provider():
    """Create a fake Tavily provider."""
    from datetime import datetime

    from app.web_search.base import WebSearchResult

    provider = AsyncMock()
    now = datetime.now(UTC)

    async def fake_search(query, max_results=5):
        return [
            WebSearchResult(
                title=f"Result {i} for: {query}",
                url=f"https://example.com/result-{i}",
                snippet=f"Snippet {i}",
                content=f"Full content for result {i}",
                provider_score=0.9 - i * 0.1,
                accessed_at=now,
            )
            for i in range(min(max_results, 3))
        ]

    provider.search = fake_search
    return provider
