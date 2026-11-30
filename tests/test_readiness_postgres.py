"""Compare the API and deployment probe against an entirely disposable PostgreSQL cluster."""

import asyncio
from importlib import import_module
from pathlib import Path

import asyncpg  # type: ignore[import-untyped]
import pytest

from app.core.database import SCHEMA_REVISION, Database


def test_readiness_agrees_with_deployment(
    disposable_postgres: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "deploy"))
    database_state = import_module("config_probes").database_state

    async def check() -> None:
        db = Database(disposable_postgres)
        connection = await asyncpg.connect(disposable_postgres.replace("+asyncpg", "", 1))
        try:
            await connection.execute("CREATE TABLE alembic_version(version_num text PRIMARY KEY)")
            for revisions, expected in [
                ([], False),
                (["old"], False),
                ([SCHEMA_REVISION], True),
                ([SCHEMA_REVISION, "old"], False),
                (["old", SCHEMA_REVISION], False),
            ]:
                await connection.execute("DELETE FROM alembic_version")
                await connection.executemany(
                    "INSERT INTO alembic_version VALUES ($1)", [(r,) for r in revisions]
                )
                assert await db.schema_is_current() is expected
                assert ((await database_state(connection, root)).state == "ok") is expected
        finally:
            await connection.close()
            await db.close()

    asyncio.run(check())
