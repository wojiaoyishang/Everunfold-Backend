"""The root initializer creates an empty database and preserves existing content/accounts."""

import asyncio
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.config import DatabaseConfig, load_settings
from app.core.database import SCHEMA_REVISION, Database
from app.modules.auth.models import User
from app.modules.auth.security import hash_password, verify_password
from app.modules.content.models import Comment, CommentLike, Content


def test_runtime_schema_revision_matches_alembic_head() -> None:
    config = Config(str(Path(__file__).resolve().parents[1] / "migrations" / "alembic.ini"))
    assert ScriptDirectory.from_config(config).get_heads() == [SCHEMA_REVISION]


def test_minimal_install_can_mount_api_and_apply_historical_revisions(
    tmp_path: Path, disposable_postgres: str
) -> None:
    root = Path(__file__).resolve().parents[1]
    shutil.copytree(
        root / "app",
        tmp_path / "app",
        ignore=lambda directory, files: {
            name
            for name in files
            if name == "__pycache__" or (name == "plugins" and Path(directory) == root / "app")
        },
    )
    plugins = tmp_path / "app/plugins"
    plugins.mkdir()
    (plugins / "__init__.py").touch()
    shutil.copytree(
        root / "migrations", tmp_path / "migrations", ignore=shutil.ignore_patterns("__pycache__")
    )
    script = """
import asyncio
import os
import sys
from pathlib import Path
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from app.core.config import Settings
from app.core.database import Database, SCHEMA_REVISION
from app.entrypoints.api import create_app
from app.modules.settings.node_management import manage_node

settings = Settings.model_validate({
    "BACKEND_BASE_URL": "http://127.0.0.1:8000",
    "database": {"url": os.environ["CHECK_DATABASE"]},
    "redis": {"url": "redis://127.0.0.1:1/0", "namespace_scope": "test-minimal"},
})
assert "/v1/auth/session" in create_app(settings).openapi()["paths"]
config = Config(str(Path("migrations/alembic.ini").resolve()))
config.attributes["settings"] = settings
command.upgrade(config, "head")

async def check():
    database = Database(settings.database.url.get_secret_value())
    try:
        async with database.session_factory() as session:
            current = await session.scalar(text("SELECT version_num FROM alembic_version"))
            assert current == SCHEMA_REVISION
            for table in ("ai_writing_settings", "glossary_hooks", "media_mirror_scans"):
                assert await session.scalar(text("SELECT to_regclass(:name)"), {"name": table})
    finally:
        await database.close()
asyncio.run(check())
assert not any(name.startswith("app.plugins.") for name in sys.modules)
"""
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        check=True,
        env={**os.environ, "PYTHONPATH": str(tmp_path), "CHECK_DATABASE": disposable_postgres},
    )

    # Developer schema comparison in a full checkout must still see the optional tables.
    compare = """
import os
from alembic import command
from alembic.config import Config
from app.core.config import load_settings
from app.core.database import Base
config = Config("migrations/alembic.ini")
config.attributes["settings"] = load_settings(
    "config.example.toml", environ={"DATABASE_URL": os.environ["CHECK_DATABASE"]}
)
command.check(config)
assert {"ai_writing_settings", "glossary_hooks", "media_mirror_scans", "shortcode_regions",
    "shortcode_region_passwords"} <= Base.metadata.tables.keys()
"""
    subprocess.run(
        [sys.executable, "-c", compare],
        cwd=root,
        check=True,
        env={**os.environ, "PYTHONPATH": str(root), "CHECK_DATABASE": disposable_postgres},
    )


@pytest.mark.parametrize(
    ("revisions", "expected"),
    [
        ([], False),
        (["old"], False),
        ([SCHEMA_REVISION], True),
        ([SCHEMA_REVISION, "old"], False),
        (["old", SCHEMA_REVISION], False),
    ],
)
def test_readiness_requires_the_complete_revision_set(revisions: list[str], expected: bool) -> None:
    database = Database.__new__(Database)
    database.engine = MagicMock(spec=AsyncEngine)
    connection = MagicMock(spec=AsyncConnection)
    database.engine.connect.return_value.__aenter__.return_value = connection
    connection.scalars.return_value = iter(revisions)
    assert asyncio.run(database.schema_is_current()) is expected
    connection.scalars.assert_awaited_once()


@pytest.mark.skipif(
    os.environ.get("RUN_DATABASE_TESTS") != "1", reason="Explicit isolated database test required"
)
def test_root_initializer_creates_migrates_and_never_resets_existing_data(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    settings = load_settings(root / "config.test.local.toml")
    original_url = make_url(settings.database.url.get_secret_value())
    assert original_url.database == "everunfold_test"
    database_name = "everunfold_init_test_" + uuid4().hex[:12]
    protected_name = "protected_existing"
    url = original_url.set(database=database_name).render_as_string(hide_password=False)
    target = settings.model_copy(update={"database": DatabaseConfig.model_validate({"url": url})})
    environment = {
        **os.environ,
        "DATABASE_URL": url,
        "EVERUNFOLD_ADMIN_USERNAME": "admin",
        "PYTHONIOENCODING": "utf-8",
    }
    environment.pop("EVERUNFOLD_ADMIN_PASSWORD", None)
    command = [
        sys.executable,
        str(root / "init.database.py"),
        "--config",
        str(root / "config.test.local.toml"),
    ]

    def invoke(*extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*command, *extra],
            env=environment,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

    async def inspect(*, seed_content: bool) -> tuple[str, int, int, int, str, str, bool]:
        database = Database(target.database.url.get_secret_value())
        try:
            async with database.session_factory() as session:
                revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
                assert revision == SCHEMA_REVISION
                admin = await session.scalar(select(User).where(User.username == "admin"))
                assert admin is not None and admin.role == "admin"
                assert verify_password(admin.password_hash, "123456")
                protected = await session.scalar(
                    select(User).where(User.username == protected_name)
                )
                if seed_content:
                    now, content_id, comment_id = datetime.now(UTC), uuid4(), uuid4()
                    session.add(
                        Content(
                            id=content_id,
                            source="test",
                            kind="article",
                            title="Keep this content",
                            path="/preserved-test",
                            published_at=now,
                            updated_at=now,
                            author="Test",
                            content=[],
                        )
                    )
                    await session.flush()
                    session.add(
                        Comment(
                            id=comment_id,
                            content_id=content_id,
                            author="Test",
                            content="Keep this comment",
                            created_at=now,
                        )
                    )
                    await session.flush()
                    session.add(
                        CommentLike(comment_id=comment_id, visitor_hash="a" * 64, created_at=now)
                    )
                    session.add(
                        User(
                            id=uuid4(),
                            username=protected_name,
                            display_name="Protected Existing",
                            password_hash=hash_password("existing-password"),
                            role="user",
                            active=False,
                            created_at=now,
                        )
                    )
                    await session.commit()
                    protected = await session.scalar(
                        select(User).where(User.username == protected_name)
                    )
                assert protected is not None
                assert protected.role == "user" and protected.active is False
                assert verify_password(protected.password_hash, "existing-password")
                counts = [
                    int(await session.scalar(select(func.count()).select_from(model)) or 0)
                    for model in (Content, Comment, CommentLike)
                ]
                return (
                    admin.password_hash,
                    counts[0],
                    counts[1],
                    counts[2],
                    protected.password_hash,
                    protected.role,
                    protected.active,
                )
        finally:
            await database.close()

    async def remove_test_database() -> None:
        assert database_name.startswith("everunfold_init_test_")
        maintenance = original_url.set(database="postgres").render_as_string(hide_password=False)
        database = Database(maintenance)
        try:
            async with database.engine.connect() as connection:
                connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
                await connection.execute(text('DROP DATABASE IF EXISTS "' + database_name + '"'))
        finally:
            await database.close()

    try:
        absent = invoke("--no-create-database")
        assert absent.returncode == 1
        first = invoke()
        assert first.returncode == 0, first.stderr
        assert "123456" not in first.stdout + first.stderr
        before = asyncio.run(inspect(seed_content=True))
        environment["EVERUNFOLD_ADMIN_PASSWORD"] = "must-not-replace-existing-password"
        repeated = invoke()
        assert repeated.returncode == 0, repeated.stderr
        protected = invoke("--admin-username", protected_name)
        assert protected.returncode == 0, protected.stderr
        assert "同名账号已存在" in protected.stdout
        assert asyncio.run(inspect(seed_content=False)) == before
        assert before[1:4] == (1, 1, 1)
    finally:
        asyncio.run(remove_test_database())
