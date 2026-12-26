"""Explicit, repeatable database creation, migration and first administrator seeding."""

import argparse
import asyncio
import base64
import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import asyncpg  # type: ignore[import-untyped]
from alembic import command
from alembic.config import Config
from argon2.low_level import ARGON2_VERSION
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url

from app.core.config import PROJECT_ROOT, Settings, configuration_path, load_settings
from app.core.database import Database
from app.core.deployment_config import read_deployment
from app.modules.auth.models import AuthAuditEvent, User
from app.modules.auth.security import PASSWORD_HASHER, hash_password, normalize_username

INSTALL_FIELDS = {
    "EVERUNFOLD_INSTALL_ADMIN_HASH",
    "EVERUNFOLD_INSTALL_TITLE",
    "EVERUNFOLD_INSTALL_LANGUAGE",
    "EVERUNFOLD_INSTALL_ZONE",
}


class InitializationError(RuntimeError):
    """Only fixed, non-secret operator guidance may be used as this exception's value."""


def validate_install_hash(encoded: str) -> None:
    """Only accept canonical Argon2id hashes with the same costs as the login service."""
    hasher = PASSWORD_HASHER
    prefix = (
        f"$argon2id$v={ARGON2_VERSION}$m={hasher.memory_cost},t={hasher.time_cost},"
        f"p={hasher.parallelism}$"
    )
    try:
        if not encoded.startswith(prefix) or len(encoded) > 160:
            raise ValueError
        salt, digest = encoded[len(prefix) :].split("$")
        for field, size in ((salt, hasher.salt_len), (digest, hasher.hash_len)):
            raw = base64.b64decode(field + "=" * (-len(field) % 4), validate=True)
            if len(raw) != size or base64.b64encode(raw).rstrip(b"=") != field.encode():
                raise ValueError
    except ValueError:
        raise InitializationError("安装凭据无效，请重新保存管理员信息。") from None


def validate_admin(username: str, password: str, *, install_hash: str = "") -> str:
    name = normalize_username(username)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", name):
        raise InitializationError("管理员账号须为 1–64 位字母、数字或 ._-，并以字母/数字开头。")
    if install_hash:
        validate_install_hash(install_hash)
    elif not password.strip() or len(password) > 1024:
        raise InitializationError("管理员初始密码不能为空，且不能超过 1024 字符。")
    return name


async def ensure_database(settings: Settings, *, create: bool) -> bool:
    url = make_url(settings.database.url.get_secret_value())
    dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    target_error: Exception | None = None
    try:
        connection = await asyncpg.connect(dsn, timeout=10)
    except (asyncpg.PostgresError, OSError) as exc:
        # Some server/driver combinations close a missing-database startup connection
        # before surfacing SQLSTATE 3D000. Confirm absence in the catalog, never guess.
        target_error = exc
    else:
        await connection.close()
        return False
    database = url.database
    if not database or len(database.encode("utf-8")) > 63:
        raise InitializationError("目标数据库名称无效。")
    maintenance = url.set(drivername="postgresql", database="postgres").render_as_string(
        hide_password=False
    )
    try:
        connection = await asyncpg.connect(maintenance, timeout=10)
    except asyncpg.InsufficientPrivilegeError as exc:
        raise InitializationError(
            "目标库连接失败，且无权连接 postgres 维护库确认目标是否存在；请先创建数据库并授权。"
        ) from exc
    try:
        exists = await connection.fetchval(
            "SELECT EXISTS(SELECT 1 FROM pg_database WHERE datname = $1)", database
        )
        if exists:
            assert target_error is not None
            raise target_error
        if not create:
            raise InitializationError("目标数据库不存在；请先创建，或不传 --no-create-database。")
        quoted = '"' + database.replace('"', '""') + '"'
        try:
            await connection.execute("CREATE DATABASE " + quoted)
        except asyncpg.InsufficientPrivilegeError as exc:
            raise InitializationError(
                "目标数据库不存在，当前数据库角色缺少 CREATEDB 权限；请先创建目标库并授权后重试。"
            ) from exc
        except asyncpg.DuplicateDatabaseError:
            return False
        return True
    finally:
        await connection.close()


async def seed_admin(
    settings: Settings,
    username: str,
    password: str,
    *,
    install_hash: str = "",
    site: dict[str, Any] | None = None,
) -> bool:
    name = validate_admin(username, password, install_hash=install_hash)
    encoded = install_hash or hash_password(password)
    database = Database(settings.database.url.get_secret_value())
    try:
        async with database.session_factory() as session:
            if site:
                from app.modules.content.models import SiteSettings

                record = await session.get(SiteSettings, 1, with_for_update=True)
                if record is None:
                    raise InitializationError("缺少初始站点记录。")
                # An obsolete installer profile must not add an administrator or
                # change the site if the original administrator was renamed.
                if await session.scalar(select(User.id).limit(1)) is not None:
                    return False
                record.data = {
                    **record.data,
                    **site,
                    "reading": {**record.data.get("reading", {}), **site["reading"]},
                }
            now = datetime.now(UTC)
            user_id = await session.scalar(
                insert(User)
                .values(
                    id=uuid4(),
                    username=name,
                    display_name=name,
                    password_hash=encoded,
                    role="admin",
                    active=True,
                    created_at=now,
                )
                .on_conflict_do_nothing(index_elements=[User.username])
                .returning(User.id)
            )
            if user_id is None:
                return False
            session.add(AuthAuditEvent(user_id=user_id, action="admin_initialized", created_at=now))
            await session.commit()
            return True
    finally:
        await database.close()


def initial_site(title: str, language: str, zone: str) -> dict[str, Any]:
    """Only the empty-database installer provides an initial site profile."""
    from app.modules.settings.languages import LanguageCatalog
    from app.modules.settings.publishing_preferences import ReadingPreferences

    if not 1 <= len(title.strip()) <= 120 or language not in ("zh-CN", "en"):
        raise InitializationError("站点名称或默认语言无效。")
    catalog = LanguageCatalog()
    if language == "en":
        catalog.default_code = "en"
        for entry in catalog.languages:
            entry.prefix = "" if entry.code == "en" else "/zh-cn"
    try:
        time_zone = ReadingPreferences(time_zone=zone).time_zone
    except ValueError:
        raise InitializationError("站点时区无效，请使用有效的 IANA 时区。") from None
    return {
        "name": title.strip(),
        "hero_title": title.strip(),
        "language_catalog": LanguageCatalog.model_validate(catalog.model_dump()).model_dump(
            mode="json"
        ),
        "reading": {"time_zone": time_zone},
    }


def deployment_credentials(
    environment: Mapping[str, str], password_env: str = "EVERUNFOLD_ADMIN_PASSWORD"
) -> tuple[str, str, dict[str, Any] | None]:
    """Validate the entire wizard profile, or an explicit terminal password."""
    if not INSTALL_FIELDS.isdisjoint(environment):
        encoded = environment.get("EVERUNFOLD_INSTALL_ADMIN_HASH", "")
        if not encoded:
            raise InitializationError("缺少安装凭据，请重新保存管理员信息。")
        validate_admin(environment.get("EVERUNFOLD_ADMIN_USERNAME", ""), "", install_hash=encoded)
        site = initial_site(
            environment.get("EVERUNFOLD_INSTALL_TITLE", ""),
            environment.get("EVERUNFOLD_INSTALL_LANGUAGE", ""),
            environment.get("EVERUNFOLD_INSTALL_ZONE", ""),
        )
        return "", encoded, site
    password = environment.get(password_env, "")
    if not 12 <= len(password) <= 1024 or not password.strip():
        raise InitializationError("请填写初始管理员密码（12 至 1024 个字符）。")
    return password, "", None


def initialize(
    settings: Settings,
    *,
    username: str = "admin",
    password: str = "",
    create_database: bool = True,
    install_hash: str = "",
    site: dict[str, Any] | None = None,
) -> tuple[bool, bool]:
    """No drops, resets, startup hooks or WordPress imports; repeated calls preserve data."""
    validate_admin(username, password, install_hash=install_hash)
    created_database = asyncio.run(ensure_database(settings, create=create_database))
    migration = Config(str(PROJECT_ROOT / "migrations" / "alembic.ini"))
    migration.attributes["settings"] = settings
    command.upgrade(migration, "head")
    created_admin = asyncio.run(
        seed_admin(settings, username, password, install_hash=install_hash, site=site)
    )
    return created_database, created_admin


def main() -> int:
    parser = argparse.ArgumentParser(
        description="显式初始化 Everunfold 数据库及默认管理员；不会清库或重置已有账号"
    )
    parser.add_argument(
        "--config", type=Path, help="配置文件；默认遵循 CONFIG_FILE/项目根目录 config.yaml"
    )
    parser.add_argument("--admin-username")
    parser.add_argument(
        "--password-env", default="EVERUNFOLD_ADMIN_PASSWORD", help="读取初始密码的环境变量名"
    )
    parser.add_argument(
        "--no-create-database", action="store_true", help="数据库不存在时退出，不申请创建"
    )
    args = parser.parse_args()
    try:
        config = configuration_path(args.config)
        environment = dict(os.environ)
        deployment = config.suffix.lower() in {".yaml", ".yml"}
        if deployment:
            environment = {**read_deployment(config).get("environment", {}), **environment}
        if deployment or not INSTALL_FIELDS.isdisjoint(environment):
            password, install_hash, site = deployment_credentials(environment, args.password_env)
        else:
            # Preserve the historical local TOML initializer only.
            password = environment.get(args.password_env, "123456")
            install_hash, site = "", None
        settings = load_settings(config, environ=environment)
        username = args.admin_username
        if username is None:
            username = environment.get("EVERUNFOLD_ADMIN_USERNAME", "admin")
        created_database, created_admin = initialize(
            settings,
            username=username,
            password=password,
            create_database=not args.no_create_database,
            install_hash=install_hash,
            site=site,
        )
    except InitializationError as exc:
        print(f"初始化未完成。{exc}")
        return 1
    except Exception as exc:
        # Database drivers may embed a DSN or SQL parameters; never print their exception values.
        print(
            f"初始化未完成（{type(exc).__name__}）。请检查配置、数据库连接/创建权限及迁移状态；已有数据未被清空。"
        )
        return 1
    print("数据库已创建并迁移。" if created_database else "数据库迁移已检查完成。")
    if created_admin:
        print("初始管理员已创建。")
    elif site:
        print("站点已有账号，保留原账号和站点设置。")
    else:
        print("同名账号已存在，密码与权限保持原样。")
    return 0
