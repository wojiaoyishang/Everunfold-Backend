"""Compare the API and deployment probe against an entirely disposable PostgreSQL cluster."""

import asyncio
import os
import secrets
import socket
import subprocess
from importlib import import_module
from pathlib import Path

import asyncpg  # type: ignore[import-untyped]
import pytest

from app.core.database import SCHEMA_REVISION, Database


@pytest.mark.skipif(not os.getenv("EVERUNFOLD_TEST_PG_BIN"), reason="needs isolated PG binaries")
def test_readiness_agrees_with_deployment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "deploy"))
    database_state = import_module("config_probes").database_state

    pg = Path(os.environ["EVERUNFOLD_TEST_PG_BIN"])
    suffix = ".exe" if os.name == "nt" else ""
    data = tmp_path / "database"
    password = secrets.token_hex(20)
    pwfile = tmp_path / "pwfile"
    pwfile.write_text(password, encoding="ascii")
    subprocess.run(
        [
            pg / f"initdb{suffix}",
            "-D",
            data,
            "-U",
            "check",
            "--locale=C",
            "-E",
            "UTF8",
            "-A",
            "scram-sha-256",
            "--pwfile",
            pwfile,
        ],
        check=True,
        capture_output=True,
    )
    pwfile.unlink()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    ctl = [str(pg / f"pg_ctl{suffix}"), "-w", "-D", str(data)]
    subprocess.run(
        [*ctl, "-l", tmp_path / "postgres.log", "-o", f"-h 127.0.0.1 -p {port}", "start"],
        check=True,
    )

    async def check() -> None:
        db = Database(f"postgresql+asyncpg://check:{password}@127.0.0.1:{port}/postgres")
        connection = await asyncpg.connect(
            host="127.0.0.1", port=port, user="check", password=password, database="postgres"
        )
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

    try:
        asyncio.run(check())
    finally:
        subprocess.run([*ctl, "-m", "fast", "stop"], check=True)
