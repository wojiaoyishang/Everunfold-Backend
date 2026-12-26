"""The web installer stores a one-way administrator credential in private YAML."""

import asyncio
import os
import secrets
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from sqlalchemy import func, select

from app.core.database import Database
from app.core.deployment_config import read_deployment
from app.modules.auth import bootstrap
from app.modules.auth.models import AuthAuditEvent, User
from app.modules.auth.security import hash_password, verify_password
from app.modules.content.models import SiteSettings
from app.modules.settings.defaults import public_settings
from tests.test_deployment_config import write_root


def wizard(encoded: str) -> dict[str, str]:
    return {
        "EVERUNFOLD_ADMIN_USERNAME": "test-admin",
        "EVERUNFOLD_INSTALL_ADMIN_HASH": encoded,
        "EVERUNFOLD_INSTALL_TITLE": " 测试站点 ",
        "EVERUNFOLD_INSTALL_LANGUAGE": "en",
        "EVERUNFOLD_INSTALL_ZONE": "America/Los_Angeles",
        "EVERUNFOLD_AUTO_INIT_EMPTY_DB": "0",
    }


def test_invalid_install_credentials_cannot_fall_back_to_plaintext() -> None:
    encoded = hash_password(secrets.token_urlsafe(25))
    profile = {**wizard(encoded), "EVERUNFOLD_ADMIN_PASSWORD": secrets.token_urlsafe(25)}
    invalid = [
        {key: value for key, value in profile.items() if key != "EVERUNFOLD_INSTALL_ADMIN_HASH"},
        {**profile, "EVERUNFOLD_INSTALL_ADMIN_HASH": ""},
        {**profile, "EVERUNFOLD_INSTALL_ADMIN_HASH": encoded.replace("m=65536", "m=8")},
        {**profile, "EVERUNFOLD_INSTALL_ADMIN_HASH": encoded.replace("v=19", "v=16")},
        {**profile, "EVERUNFOLD_INSTALL_ADMIN_HASH": encoded[:-1] + "#"},
        {**profile, "EVERUNFOLD_ADMIN_USERNAME": ""},
        {**profile, "EVERUNFOLD_INSTALL_LANGUAGE": "unknown"},
        {**profile, "EVERUNFOLD_INSTALL_ZONE": "No/SuchZone"},
        {**profile, "EVERUNFOLD_INSTALL_TITLE": " "},
        {"EVERUNFOLD_ADMIN_PASSWORD": " " * 30},
        {},
    ]
    for values in invalid:
        with pytest.raises(bootstrap.InitializationError):
            bootstrap.deployment_credentials(values)
    assert bootstrap.deployment_credentials(profile)[:2] == ("", encoded)


def test_deployment_without_credentials_stops_before_migrations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_root(tmp_path)
    with (
        patch.dict(os.environ, {"CONFIG_FILE": str(config)}, clear=True),
        patch.object(sys, "argv", ["init.database.py"]),
        patch.object(bootstrap, "initialize") as initialize,
    ):
        assert bootstrap.main() == 1
        initialize.assert_not_called()
    assert "初始管理员密码" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("language", "zone", "prefixes"),
    [
        ("zh-CN", "Asia/Shanghai", {"zh-CN": "", "en": "/en"}),
        ("en", "America/Los_Angeles", {"zh-CN": "/zh-cn", "en": ""}),
    ],
)
def test_install_from_yaml_seeds_once(
    tmp_path: Path, disposable_postgres: str, language: str, zone: str, prefixes: dict[str, str]
) -> None:
    root = Path(__file__).resolve().parents[1]
    config = write_root(tmp_path)
    document = read_deployment(config)
    password = secrets.token_urlsafe(25) + " 中文 "
    encoded = hash_password(password)
    document["environment"].update(
        wizard(encoded),
        DATABASE_URL=disposable_postgres,
        REDIS_URL="redis://127.0.0.1:1/0",
        EVERUNFOLD_INSTALL_LANGUAGE=language,
        EVERUNFOLD_INSTALL_ZONE=zone,
    )

    def run() -> None:
        config.write_text(yaml.safe_dump(document), encoding="utf-8")
        env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ}
        result = subprocess.run(
            [sys.executable, "init.database.py", "--config", str(config), "--no-create-database"],
            env={**env, "PYTHONIOENCODING": "utf-8"},
            cwd=root,
            capture_output=True,
            encoding="utf-8",
            timeout=60,
        )
        assert result.returncode == 0
        assert encoded not in result.stdout + result.stderr

    async def verify() -> None:
        db = Database(disposable_postgres)
        try:
            async with db.session_factory() as session:
                user = (await session.scalars(select(User))).one()
                assert user.username == "test-admin" and user.role == "admin" and user.active
                assert user.password_hash == encoded
                assert verify_password(user.password_hash, password)
                assert not verify_password(user.password_hash, "123456")
                assert (
                    await session.scalar(
                        select(func.count()).where(AuthAuditEvent.action == "admin_initialized")
                    )
                    == 1
                )
                record = await session.get(SiteSettings, 1)
                assert record is not None
                settings = public_settings(record.data)
                assert settings.site.name == settings.theme.hero_title == "测试站点"
                assert settings.site.reading.time_zone == zone
                catalog = settings.site.language_catalog
                assert catalog.default_code == language
                assert {
                    item.code: item.prefix for item in catalog.languages if item.enabled
                } == prefixes
        finally:
            await db.close()

    run()
    asyncio.run(verify())
    document["environment"].update(
        EVERUNFOLD_ADMIN_USERNAME="changed",
        EVERUNFOLD_INSTALL_ADMIN_HASH=hash_password(secrets.token_urlsafe(25)),
        EVERUNFOLD_INSTALL_TITLE="Changed",
        EVERUNFOLD_INSTALL_ZONE="UTC",
    )
    run()
    asyncio.run(verify())
