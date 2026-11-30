import os
import secrets
import socket
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.core.config import Settings


@pytest.fixture
def test_settings() -> Settings:
    return Settings.model_validate(
        {
            "BACKEND_BASE_URL": "http://127.0.0.1:8000",
            "database": {"url": "postgresql+asyncpg://test:test@127.0.0.1:1/everunfold_test"},
            "redis": {"url": "redis://127.0.0.1:1/0", "namespace_scope": "test-unit"},
        }
    )


@pytest.fixture
def disposable_postgres(tmp_path: Path) -> Iterator[str]:
    """Never accept a connection string: the fixture owns a new loopback-only cluster."""
    binaries = os.getenv("EVERUNFOLD_TEST_PG_BIN")
    if not binaries:
        pytest.skip("needs isolated PostgreSQL binaries")
    pg = Path(binaries)
    suffix = ".exe" if os.name == "nt" else ""
    data = tmp_path / "database"
    password = secrets.token_hex(20)
    pwfile = tmp_path / "pwfile"
    pwfile.write_text(password, encoding="ascii")
    try:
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
    finally:
        pwfile.unlink()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    ctl = [str(pg / f"pg_ctl{suffix}"), "-w", "-D", str(data)]
    subprocess.run(
        [
            *ctl,
            "-l",
            tmp_path / "postgres.log",
            "-o",
            f"-h 127.0.0.1 -p {port} -c unix_socket_directories=",
            "start",
        ],
        check=True,
    )
    try:
        yield f"postgresql+asyncpg://check:{password}@127.0.0.1:{port}/postgres"
    finally:
        subprocess.run([*ctl, "-m", "fast", "stop"], check=True)
