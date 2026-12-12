import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.requests import Request

from app.core.config import PROJECT_ROOT, Settings
from app.core.database import Database
from app.core.request_ip import SavedRequestIPPolicy
from app.entrypoints.api import create_app
from app.modules.auth.login_guard import client_address, require_address
from app.modules.auth.mail_codes import code_digest, open_code, seal_code
from app.modules.auth.recovery_models import PasswordRecovery
from app.modules.auth.registration_models import PendingRegistration
from app.modules.auth.security import token_digest
from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings
from app.modules.notifications.catalog import (
    EMAIL_VERIFICATION,
    PASSWORD_RECOVERY,
    REGISTRATION_VERIFICATION,
)


def test_trusted_proxy_rate_identity_is_per_visitor() -> None:
    policy = SavedRequestIPPolicy(source="x-real-ip", trusted_proxies=["192.0.2.10"])

    def address(peer: str, forwarding: bytes) -> str | None:
        return client_address(
            Request(
                {
                    "type": "http",
                    "client": (peer, 12345),
                    "headers": [(b"x-real-ip", forwarding)],
                }
            ),
            policy,
        )

    assert address("192.0.2.10", b"198.51.100.1") == "198.51.100.1"
    assert address("192.0.2.10", b"198.51.100.2") == "198.51.100.2"
    assert address("198.51.100.1", b"198.51.100.2") == "198.51.100.1"
    with pytest.raises(AuthFailure) as invalid:
        require_address(address("192.0.2.10", b""))
    assert invalid.value.status == 503


def test_anonymous_session_quota_through_trusted_proxy(
    disposable_postgres: str, test_settings: Settings
) -> None:
    settings = Settings.model_validate(
        {
            **test_settings.model_dump(),
            "database": {"url": disposable_postgres},
            "auth": {"bootstrap_attempts_per_ip": 1},
        }
    )
    config = Config(str(PROJECT_ROOT / "migrations" / "alembic.ini"))
    config.attributes["settings"] = settings
    command.upgrade(config, "head")

    async def configure_proxy() -> None:
        db = Database(disposable_postgres)
        try:
            async with db.session() as session, session.begin():
                row = await session.get(SiteSettings, 1)
                if row is None:
                    row = SiteSettings(id=1, data={})
                    session.add(row)
                row.data = {
                    **row.data,
                    "request_ip_policy": {
                        "trusted_proxies": ["192.0.2.10"],
                        "source": "x-real-ip",
                    },
                }
        finally:
            await db.close()

    asyncio.run(configure_proxy())
    with TestClient(create_app(settings), client=("192.0.2.10", 9000)) as client:
        for ip, expected in (("198.51.100.1", 200), ("198.51.100.2", 200), ("198.51.100.1", 429)):
            client.cookies.clear()
            assert client.get("/v1/auth/session", headers={"X-Real-IP": ip}).status_code == expected


def test_codes_are_bound_to_request_purpose_and_application_key(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = test_settings.auth
    monkeypatch.setenv(auth.application_master_key_env, "test-master-key-" * 4)
    identity = uuid4()
    code = "012345"
    stored = seal_code(auth, EMAIL_VERIFICATION, identity, code)
    assert open_code(auth, EMAIL_VERIFICATION, identity, stored) == code
    assert open_code(auth, EMAIL_VERIFICATION, uuid4(), stored) == ""
    assert open_code(auth, PASSWORD_RECOVERY, identity, stored) == ""
    assert open_code(auth, EMAIL_VERIFICATION, identity, code) == ""
    salt = "v1:fixture"
    hashed = code_digest(auth, EMAIL_VERIFICATION, identity, salt, code)
    monkeypatch.setenv(auth.application_master_key_env, "another-test-key-" * 4)
    assert code_digest(auth, EMAIL_VERIFICATION, identity, salt, code) != hashed
    assert open_code(auth, EMAIL_VERIFICATION, identity, stored) == ""


def test_existing_password_mail_migrates_with_live_code(
    disposable_postgres: str, test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings.model_validate(
        {**test_settings.model_dump(), "database": {"url": disposable_postgres}}
    )
    monkeypatch.setenv(settings.auth.application_master_key_env, "test-master-key-" * 4)
    config = Config(str(PROJECT_ROOT / "migrations" / "alembic.ini"))
    config.attributes["settings"] = settings
    previous = "0072_git_blog_sync"
    identity = uuid4()
    raw = "r" * 32
    signup_id = uuid4()
    short = "012345"

    async def seed() -> None:
        db = Database(disposable_postgres)
        try:
            now = datetime.now(UTC)
            async with db.session() as session, session.begin():
                session.add(
                    PasswordRecovery(
                        id=identity,
                        session_hash="s" * 64,
                        user_id=None,
                        user_revision=0,
                        auth_version=0,
                        policy_epoch=0,
                        email="",
                        mail_profile_id="fixture",
                        mail_revision=0,
                        code_hash=token_digest(raw),
                        delivery_code=raw,
                        status="queued",
                        attempts=0,
                        created_at=now,
                        expires_at=now + timedelta(minutes=15),
                    )
                )
                session.add(
                    PendingRegistration(
                        id=signup_id,
                        session_hash="z" * 64,
                        username="fixture",
                        display_name="fixture",
                        email="member@example.test",
                        password_hash="test",
                        locale="en",
                        salt="old-salt",
                        code_hash=code_digest(
                            settings.auth, REGISTRATION_VERIFICATION, signup_id, "old-salt", short
                        ),
                        delivery_code=short,
                        mail_profile_id="fixture",
                        mail_revision=0,
                        status="queued",
                        attempts=0,
                        created_at=now,
                        expires_at=now + timedelta(minutes=15),
                    )
                )
        finally:
            await db.close()

    async def read() -> tuple[str, str, str, str]:
        db = Database(disposable_postgres)
        try:
            async with db.session() as session:
                signup = await session.get(PendingRegistration, signup_id)
                assert signup is not None
                recovery = (await session.scalars(select(PasswordRecovery.delivery_code))).one()
                return recovery, signup.delivery_code, signup.salt, signup.code_hash
        finally:
            await db.close()

    command.upgrade(config, previous)
    asyncio.run(seed())
    command.upgrade(config, "0073_auth_delivery_sync_cache")
    stored, encrypted, salt, digest = asyncio.run(read())
    assert open_code(settings.auth, REGISTRATION_VERIFICATION, signup_id, encrypted) == short
    assert salt == "v1:old-salt"
    assert code_digest(settings.auth, REGISTRATION_VERIFICATION, signup_id, salt, short) == digest
    assert (
        stored.startswith("v1:")
        and open_code(settings.auth, PASSWORD_RECOVERY, identity, stored) == raw
    )
    command.downgrade(config, previous)
    recovered, original, salt, digest = asyncio.run(read())
    assert (recovered, original, salt) == (raw, short, "old-salt")
    assert code_digest(settings.auth, REGISTRATION_VERIFICATION, signup_id, salt, short) == digest
