"""Alembic async environment configuration."""

# Alembic initializes logging and dynamic configuration before loading project
# models, so these imports intentionally occur after executable setup below.
# ruff: noqa: E402

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

from app.core.config import settings

config.set_main_option("sqlalchemy.url", settings.database_url)

# Import all models so Alembic detects them
from app.db.base import Base  # noqa: F401
from app.db.models import source, verification  # noqa: F401
from app.db.models.agent_run import AgentRun  # noqa: F401
from app.db.models.audit_event import AuditEvent  # noqa: F401
from app.db.models.auth_session import AuthSession  # noqa: F401
from app.db.models.background_job import BackgroundJob  # noqa: F401
from app.db.models.conversation import Conversation, ConversationKnowledgeBase  # noqa: F401
from app.db.models.document import Document  # noqa: F401
from app.db.models.knowledge_base import KnowledgeBase  # noqa: F401
from app.db.models.message import Message  # noqa: F401
from app.db.models.partition import Partition  # noqa: F401
from app.db.models.partition_member import PartitionMember  # noqa: F401
from app.db.models.user import User  # noqa: F401
from app.db.models.web_search_cache import WebSearchCache  # noqa: F401
from app.verification.policy import PartitionEgressPolicy  # noqa: F401

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection):
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
