"""Explicit Alembic process; application startup never invokes this module."""

import asyncio

from alembic import context
from sqlalchemy import Connection, pool
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import load_settings
from app.core.database import Base

settings = context.config.attributes.get("settings") or load_settings()


def run_configured_migrations() -> None:
    # Alembic supplies revision_context for both CLI and programmatic autogenerate/check.
    # Applying explicit historical revisions only needs their migration scripts.
    if "revision_context" in context.get_context().opts:
        from migrations import model_metadata  # noqa: F401

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_offline() -> None:
    context.configure(
        url=settings.database.url.get_secret_value(),
        target_metadata=Base.metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    run_configured_migrations()


def run_with_connection(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=Base.metadata, compare_type=True)
    run_configured_migrations()


async def run_migrations_online() -> None:
    engine = create_async_engine(
        settings.database.url.get_secret_value(), poolclass=pool.NullPool, hide_parameters=True
    )
    try:
        async with engine.connect() as connection:
            # Serialize only explicitly invoked migrations; normal processes never take this lock.
            await connection.exec_driver_sql("SELECT pg_advisory_lock(730104210)")
            await connection.commit()
            try:
                await connection.run_sync(run_with_connection)
            finally:
                await connection.exec_driver_sql("SELECT pg_advisory_unlock(730104210)")
                await connection.commit()
    finally:
        await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
