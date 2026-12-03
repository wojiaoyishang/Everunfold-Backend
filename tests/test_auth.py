"""Browser authentication boundaries and real PostgreSQL account/session behavior."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import delete, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import AuthConfig, CORSConfig, Settings, load_settings
from app.core.database import Database
from app.entrypoints.api import create_app
from app.modules.auth.bootstrap import seed_admin
from app.modules.auth.models import (
    AccountOperation,
    AuthAuditEvent,
    AuthRateLimit,
    BrowserSession,
    User,
)
from app.modules.auth.schemas import AuthContract
from app.modules.auth.security import (
    csrf_token,
    new_session_token,
    token_digest,
    valid_csrf,
    verify_password,
)
from app.modules.auth.two_factor_service import totp
from app.modules.notifications.catalog import TWO_FACTOR_ENABLED, TWO_FACTOR_RECOVERY_USED
from app.modules.notifications.models import NotificationEvent
from tools.export_auth_contract import build_schema

ORIGIN = "http://127.0.0.1:3000"


def test_csrf_is_bound_to_session_and_rejects_non_ascii() -> None:
    token, other = new_session_token(), new_session_token()
    assert valid_csrf(token, csrf_token(token))
    for invalid in (None, "", "é" * 64, csrf_token(other), "a" * 10000):
        assert not valid_csrf(token, invalid)
    assert csrf_token(token) != token_digest(token)


def test_auth_contract_matches_published_schema() -> None:
    document = json.loads(Path("contracts/auth-v0.1.schema.json").read_text(encoding="utf-8"))
    assert document == build_schema()
    assert AuthContract.model_json_schema()["title"] == "AuthContract"
    assert document["x-everunfold-credentials"] == "include"


@pytest.mark.parametrize(
    "auth",
    [
        {"cookie_name": "__Host-session"},
        {"cookie_name": "__Secure-session"},
        {"cookie_samesite": "none", "cookie_secure": False},
        {"cookie_domain": "evil.example"},
    ],
)
def test_cookie_config_rejects_incompatible_scope(
    test_settings: Settings, auth: dict[str, Any]
) -> None:
    values = test_settings.model_dump()
    values["auth"] = auth
    with pytest.raises(ValidationError):
        Settings.model_validate(values)


def test_https_requires_secure_and_cors_rejects_wildcards(test_settings: Settings) -> None:
    values = test_settings.model_dump()
    values["BACKEND_BASE_URL"] = "https://api.example.com"
    values["auth"] = {}
    assert Settings.model_validate(values).auth.cookie_secure is True
    values["auth"] = {"cookie_secure": False}
    with pytest.raises(ValidationError):
        Settings.model_validate(values)
    values["BACKEND_BASE_URL"] = "http://api.example.com"
    values["auth"] = {"cookie_secure": True}
    with pytest.raises(ValidationError):
        Settings.model_validate(values)
    with pytest.raises(ValidationError):
        CORSConfig(allowed_origins=["*"])


def test_origin_cors_body_limit_and_auth_errors_are_private(test_settings: Settings) -> None:
    settings = test_settings.model_copy(update={"cors": CORSConfig(allowed_origins=[ORIGIN])})
    with TestClient(create_app(settings)) as client:
        preflight = client.options(
            "/v1/auth/login",
            headers={
                "Origin": ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type,X-CSRF-Token",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers["access-control-allow-origin"] == ORIGIN
        assert preflight.headers["access-control-allow-credentials"] == "true"
        for origin in (None, "null", "https://evil.example", ORIGIN + ".evil.example"):
            headers = {} if origin is None else {"Origin": origin}
            response = client.post(
                "/v1/auth/login", json={"username": "admin", "password": "secret"}, headers=headers
            )
            assert response.status_code == 403
            assert response.json()["code"] == 40310
            assert "no-store" in response.headers["cache-control"]
            assert "set-cookie" not in response.headers
        too_large = client.post(
            "/v1/auth/login",
            content=b" " * 17000,
            headers={"Origin": ORIGIN, "Content-Type": "application/json"},
        )
        assert too_large.status_code == 413
        assert too_large.headers["access-control-allow-origin"] == ORIGIN
        assert too_large.headers["access-control-allow-credentials"] == "true"
        invalid = client.post(
            "/v1/auth/login",
            json={"username": "a", "password": "never-echo", "unknown": True},
            headers={"Origin": ORIGIN},
        )
        assert invalid.status_code == 422 and "never-echo" not in invalid.text
        assert "no-store" in invalid.headers["cache-control"]
        assert invalid.headers["access-control-allow-origin"] == ORIGIN
        assert invalid.headers["access-control-allow-credentials"] == "true"


@pytest.fixture
def auth_client() -> Iterator[tuple[TestClient, Settings, str, str]]:
    if os.environ.get("RUN_DATABASE_TESTS") != "1":
        pytest.skip("Dedicated PostgreSQL test database required")
    settings = load_settings(os.environ.get("TEST_CONFIG_FILE", "config.test.local.toml"))
    assert make_url(settings.database.url.get_secret_value()).database == "everunfold_test"
    assert settings.redis.namespace_scope.startswith("test")
    settings = settings.model_copy(
        update={
            "cors": CORSConfig(allowed_origins=[ORIGIN]),
            "auth": AuthConfig(login_attempts_per_account=3),
        }
    )
    suffix = uuid4().hex
    name, peer = "auth_" + suffix, "qa_" + suffix
    asyncio.run(seed_admin(settings, name, "123456"))
    try:
        with TestClient(create_app(settings), client=(peer, 50000)) as client:
            yield client, settings, name, peer
    finally:

        async def clean() -> None:
            database = Database(settings.database.url.get_secret_value())
            try:
                async with database.session_factory() as session:
                    user_id = await session.scalar(select(User.id).where(User.username == name))
                    await session.execute(
                        delete(AuthAuditEvent).where(AuthAuditEvent.user_id == user_id)
                    )
                    await session.execute(
                        delete(NotificationEvent).where(NotificationEvent.subject_id == user_id)
                    )
                    await session.execute(
                        delete(AccountOperation).where(AccountOperation.actor_id == user_id)
                    )
                    await session.execute(delete(User).where(User.id == user_id))
                    keys = [
                        "bootstrap:" + peer,
                        "login-ip:" + peer,
                        "login-account:" + name,
                        "login-account:" + name + "@example.test",
                    ]
                    await session.execute(
                        delete(AuthRateLimit).where(
                            AuthRateLimit.key_hash.in_(
                                [hashlib.sha256(key.encode()).hexdigest() for key in keys]
                            )
                        )
                    )
                    await session.commit()
            finally:
                await database.close()

        asyncio.run(clean())


def login(client: TestClient, name: str, *, remember_me: bool = False) -> dict[str, Any]:
    initial = client.get("/v1/auth/session", headers={"Origin": ORIGIN})
    assert initial.status_code == 200
    response = client.post(
        "/v1/auth/login",
        json={"username": name, "password": "123456", "remember_me": remember_me},
        headers={"Origin": ORIGIN, "X-CSRF-Token": initial.json()["data"]["csrf_token"]},
    )
    assert response.status_code == 200
    return dict(response.json()["data"])


def assert_login_lifetime(
    valid_until: str, cookie_header: str, settings: Settings, lifetime: timedelta
) -> None:
    cookie = SimpleCookie()
    cookie.load(cookie_header)
    seconds = lifetime.total_seconds()
    assert seconds - 5 <= int(cookie[settings.auth.cookie_name]["max-age"]) <= seconds
    assert (
        lifetime - timedelta(seconds=5)
        <= datetime.fromisoformat(valid_until) - datetime.now(UTC)
        <= lifetime
    )


@pytest.mark.parametrize("remember_me", [False, True])
def test_login_cookie_and_absolute_expiry(
    auth_client: tuple[TestClient, Settings, str, str], remember_me: bool
) -> None:
    client, settings, name, _ = auth_client
    guest = client.get("/v1/auth/session").json()["data"]
    response = client.post(
        "/v1/auth/login",
        json={
            "username": name,
            "password": "123456",
            **({"remember_me": True} if remember_me else {}),
        },
        headers={"Origin": ORIGIN, "X-CSRF-Token": guest["csrf_token"]},
    )
    assert response.status_code == 200
    state = response.json()["data"]
    lifetime = (
        timedelta(days=30) if remember_me else timedelta(seconds=settings.auth.session_seconds)
    )
    assert_login_lifetime(state["expires_at"], response.headers["set-cookie"], settings, lifetime)
    old_cookie = client.cookies.get(settings.auth.cookie_name)
    returned = client.get("/v1/auth/session")
    assert returned.json()["data"]["expires_at"] == state["expires_at"]
    assert "set-cookie" not in returned.headers

    changed = client.post(
        "/v1/account/password",
        json={
            "operation_id": str(uuid4()),
            "expected_revision": 1,
            "current_password": "123456",
            "new_password": "replace-fixture-password",
        },
        headers={"Origin": ORIGIN, "X-CSRF-Token": state["csrf_token"]},
    )
    assert changed.status_code == 200
    active = changed.json()["data"]
    if remember_me:
        assert active["expires_at"] == state["expires_at"]
    assert_login_lifetime(active["expires_at"], changed.headers["set-cookie"], settings, lifetime)
    assert client.cookies.get(settings.auth.cookie_name) != old_cookie
    assert not client.get(
        "/v1/auth/session", headers={"Cookie": f"{settings.auth.cookie_name}={old_cookie}"}
    ).json()["data"]["authenticated"]


def test_totp_login_recovery_and_replay(
    auth_client: tuple[TestClient, Settings, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, settings, name, _ = auth_client
    monkeypatch.setenv(settings.auth.totp_master_key_env, "t" * 43)
    state = login(client, name)
    headers = {"Origin": ORIGIN, "X-CSRF-Token": state["csrf_token"]}
    setup = client.post(
        "/v1/account/two-factor/setup",
        json={"current_password": "123456"},
        headers=headers,
    )
    assert setup.status_code == 200
    secret = setup.json()["data"]["secret"]
    code = totp(secret, int(__import__("time").time()) // 30)
    activated = client.post("/v1/account/two-factor/activate", json={"code": code}, headers=headers)
    assert activated.status_code == 200
    recovery = activated.json()["data"]["recovery_codes"][0]
    assert len(activated.json()["data"]["recovery_codes"]) == 10
    factor_state = client.get("/v1/account/two-factor", headers={"Origin": ORIGIN})
    assert factor_state.json()["data"]["enabled"]
    client.post("/v1/auth/logout", headers=headers)
    pending = login(client, name, remember_me=True)
    assert datetime.fromisoformat(pending["expires_at"]) <= datetime.now(UTC) + timedelta(
        seconds=settings.auth.pre_session_seconds
    )
    assert pending["authenticated"] is False and pending["mfa_required"] is True
    assert client.get("/v1/admin/session", headers={"Origin": ORIGIN}).status_code == 401
    challenge_headers = {"Origin": ORIGIN, "X-CSRF-Token": pending["csrf_token"]}
    failed = client.post(
        "/v1/auth/login/second-factor", json={"code": "000000"}, headers=challenge_headers
    )
    assert failed.status_code == 401
    completed = client.post(
        "/v1/auth/login/second-factor",
        json={"code": recovery, "remember_me": True},
        headers=challenge_headers,
    )
    assert completed.status_code == 200 and completed.json()["data"]["authenticated"]
    replay = client.post(
        "/v1/auth/login/second-factor", json={"code": recovery}, headers=challenge_headers
    )
    assert replay.status_code == 403
    active = completed.json()["data"]
    assert_login_lifetime(
        active["expires_at"], completed.headers["set-cookie"], settings, timedelta(days=30)
    )
    client.post("/v1/auth/logout", headers={"Origin": ORIGIN, "X-CSRF-Token": active["csrf_token"]})
    second = login(client, name)
    used = client.post(
        "/v1/auth/login/second-factor",
        json={"code": recovery},
        headers={"Origin": ORIGIN, "X-CSRF-Token": second["csrf_token"]},
    )
    assert used.status_code == 401

    async def check_notices() -> None:
        database = Database(settings.database.url.get_secret_value())
        try:
            async with database.session_factory() as session:
                events = (
                    await session.scalars(
                        select(NotificationEvent).where(
                            NotificationEvent.resource_id == state["user"]["id"],
                            NotificationEvent.resource_type == "user",
                        )
                    )
                ).all()
                assert sorted(event.event_type for event in events) == [
                    TWO_FACTOR_ENABLED,
                    TWO_FACTOR_RECOVERY_USED,
                ]
                assert all(str(event.subject_id) == state["user"]["id"] for event in events)
                assert all(
                    secret not in json.dumps(event.data) and recovery not in json.dumps(event.data)
                    for event in events
                )
        finally:
            await database.close()

    asyncio.run(check_notices())


def test_verified_email_login_and_shared_account_limit(
    auth_client: tuple[TestClient, Settings, str, str],
) -> None:
    client, settings, name, _ = auth_client
    email = name + "@example.test"

    async def set_email(verified: bool) -> None:
        database = Database(settings.database.url.get_secret_value())
        try:
            async with database.session_factory() as session:
                await session.execute(
                    update(User)
                    .where(User.username == name)
                    .values(email=email, email_verified_at=datetime.now(UTC) if verified else None)
                )
                await session.commit()
        finally:
            await database.close()

    asyncio.run(set_email(False))
    csrf = client.get("/v1/auth/session").json()["data"]["csrf_token"]
    headers = {"Origin": ORIGIN, "X-CSRF-Token": csrf}
    denied = client.post(
        "/v1/auth/login", json={"username": email, "password": "123456"}, headers=headers
    )
    assert denied.status_code == 401
    asyncio.run(set_email(True))
    for identifier in (name, email.upper(), name):
        response = client.post(
            "/v1/auth/login",
            json={"username": identifier, "password": "incorrect"},
            headers=headers,
        )
        assert response.status_code == 401
    blocked = client.post(
        "/v1/auth/login", json={"username": email, "password": "123456"}, headers=headers
    )
    assert blocked.status_code == 429


def test_verified_email_login_accepts_case_insensitive_address(
    auth_client: tuple[TestClient, Settings, str, str],
) -> None:
    client, settings, name, _ = auth_client
    email = name + "@example.test"

    async def set_email() -> None:
        database = Database(settings.database.url.get_secret_value())
        try:
            async with database.session_factory() as session:
                await session.execute(
                    update(User)
                    .where(User.username == name)
                    .values(email=email, email_verified_at=datetime.now(UTC))
                )
                await session.commit()
        finally:
            await database.close()

    asyncio.run(set_email())
    assert login(client, email.upper())["user"]["username"] == name


def test_email_login_requires_current_mailbox_proof(
    auth_client: tuple[TestClient, Settings, str, str],
) -> None:
    client, settings, name, _ = auth_client
    email = name + "@example.test"

    async def set_state(*, verified: bool, reviewed: bool) -> None:
        database = Database(settings.database.url.get_secret_value())
        try:
            async with database.session_factory() as session:
                await session.execute(
                    update(User)
                    .where(User.username == name)
                    .values(
                        email=email,
                        email_verified_at=datetime.now(UTC) if verified else None,
                        email_reviewed_at=datetime.now(UTC) if reviewed else None,
                    )
                )
                await session.commit()
        finally:
            await database.close()

    async def clear_limit() -> None:
        database = Database(settings.database.url.get_secret_value())
        try:
            async with database.session_factory() as session:
                keys = ["login-account:" + name, "login-account:" + email]
                await session.execute(
                    delete(AuthRateLimit).where(
                        AuthRateLimit.key_hash.in_(
                            [hashlib.sha256(key.encode()).hexdigest() for key in keys]
                        )
                    )
                )
                await session.commit()
        finally:
            await database.close()

    asyncio.run(set_state(verified=False, reviewed=True))
    csrf = client.get("/v1/auth/session").json()["data"]["csrf_token"]
    response = client.post(
        "/v1/auth/login",
        json={"username": email, "password": "123456"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf},
    )
    assert response.status_code == 401
    asyncio.run(clear_limit())
    asyncio.run(set_state(verified=True, reviewed=False))
    state = login(client, email)
    assert state["authenticated"] is True
    client.post("/v1/auth/logout", headers={"Origin": ORIGIN, "X-CSRF-Token": state["csrf_token"]})
    asyncio.run(clear_limit())
    asyncio.run(set_state(verified=False, reviewed=False))
    csrf = client.get("/v1/auth/session").json()["data"]["csrf_token"]
    response = client.post(
        "/v1/auth/login",
        json={"username": email, "password": "123456"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf},
    )
    assert response.status_code == 401


def test_login_rotates_cookie_csrf_and_logout_revokes(
    auth_client: tuple[TestClient, Settings, str, str],
) -> None:
    client, settings, name, _ = auth_client
    guest = client.get("/v1/auth/session", headers={"Origin": ORIGIN})
    old_cookie = client.cookies.get(settings.auth.cookie_name)
    old_csrf = guest.json()["data"]["csrf_token"]
    assert guest.json()["data"]["authenticated"] is False
    assert "HttpOnly" in guest.headers["set-cookie"] and "Path=/v1" in guest.headers["set-cookie"]
    assert "SameSite=lax" in guest.headers["set-cookie"]
    state = login(client, name, remember_me=True)
    active_cookie = client.cookies.get(settings.auth.cookie_name)
    assert state["authenticated"] and state["user"]["role"] == "admin"
    assert old_cookie != active_cookie and old_csrf != state["csrf_token"]
    assert client.get("/v1/admin/session", headers={"Origin": ORIGIN}).status_code == 200
    old = client.get(
        "/v1/admin/session",
        headers={"Origin": ORIGIN, "Cookie": f"{settings.auth.cookie_name}={old_cookie}"},
    )
    assert old.status_code == 401
    missing = client.post("/v1/auth/logout", headers={"Origin": ORIGIN})
    assert missing.status_code == 403
    stale = client.post("/v1/auth/logout", headers={"Origin": ORIGIN, "X-CSRF-Token": old_csrf})
    assert stale.status_code == 403
    logout = client.post(
        "/v1/auth/logout", headers={"Origin": ORIGIN, "X-CSRF-Token": state["csrf_token"]}
    )
    assert logout.status_code == 200 and logout.json()["data"]["user"] is None
    assert (
        client.get(
            "/v1/admin/session",
            headers={"Origin": ORIGIN, "Cookie": f"{settings.auth.cookie_name}={active_cookie}"},
        ).status_code
        == 401
    )

    async def stored() -> None:
        database = Database(settings.database.url.get_secret_value())
        try:
            async with database.session_factory() as session:
                user = await session.scalar(select(User).where(User.username == name))
                assert user is not None and user.password_hash.startswith("$argon2id$")
                assert verify_password(user.password_hash, "123456")
                assert await session.get(BrowserSession, str(active_cookie)) is None
                assert await session.get(BrowserSession, token_digest(str(active_cookie))) is None
        finally:
            await database.close()

    asyncio.run(stored())


def test_wrong_credentials_rate_limit_and_csrf_before_password(
    auth_client: tuple[TestClient, Settings, str, str],
) -> None:
    client, _, name, _ = auth_client
    state = client.get("/v1/auth/session").json()["data"]
    for _ in range(2):
        denied = client.post(
            "/v1/auth/login",
            json={"username": name, "password": "wrong"},
            headers={"Origin": ORIGIN},
        )
        assert denied.status_code == 403
    for _ in range(3):
        denied = client.post(
            "/v1/auth/login",
            json={"username": name, "password": "wrong"},
            headers={"Origin": ORIGIN, "X-CSRF-Token": state["csrf_token"]},
        )
        assert denied.status_code == 401 and denied.json()["code"] == 40110
    limited = client.post(
        "/v1/auth/login",
        json={"username": name, "password": "123456"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": state["csrf_token"]},
    )
    assert limited.status_code == 429 and limited.json()["code"] == 42901
    assert int(limited.headers["retry-after"]) > 0


def test_admin_permission_disabled_user_and_expiry(
    auth_client: tuple[TestClient, Settings, str, str],
) -> None:
    client, settings, name, _ = auth_client
    login(client, name)

    async def change(*, role: str = "admin", active: bool = True, expire: bool = False) -> None:
        database = Database(settings.database.url.get_secret_value())
        try:
            async with database.session_factory() as session:
                await session.execute(
                    update(User).where(User.username == name).values(role=role, active=active)
                )
                if expire:
                    await session.execute(
                        update(BrowserSession)
                        .where(
                            BrowserSession.token_hash
                            == token_digest(str(client.cookies.get(settings.auth.cookie_name)))
                        )
                        .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
                    )
                await session.commit()
        finally:
            await database.close()

    asyncio.run(change(role="user"))
    assert client.get("/v1/admin/session").status_code == 403
    asyncio.run(change(active=False))
    assert client.get("/v1/admin/session").status_code == 401
    asyncio.run(change())
    login(client, name)
    asyncio.run(change(expire=True))
    assert client.get("/v1/admin/session").status_code == 401


def test_failed_database_commit_never_sets_session_cookie(
    auth_client: tuple[TestClient, Settings, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _, _, _ = auth_client

    async def fail_commit(self: AsyncSession) -> None:
        raise SQLAlchemyError("commit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", fail_commit)
        response = client.get("/v1/auth/session", headers={"Origin": ORIGIN})
    assert response.status_code == 503 and response.json()["success"] is False
    assert "set-cookie" not in response.headers
    assert "no-store" in response.headers["cache-control"]


def test_sessions_and_login_limits_are_shared_by_independent_processes(
    auth_client: tuple[TestClient, Settings, str, str],
) -> None:
    _, _, name, peer = auth_client
    script = """
import asyncio, json, os, sys
from anyio import CapacityLimiter
from sqlalchemy.engine import make_url
from app.core.config import AuthConfig, load_settings
from app.core.database import Database
from app.modules.auth.service import AuthService, AuthFailure
payload = json.load(sys.stdin)
async def run():
    settings = load_settings(os.environ.get('TEST_CONFIG_FILE', 'config.test.local.toml'))
    assert make_url(settings.database.url.get_secret_value()).database == 'everunfold_test'
    database = Database(settings.database.url.get_secret_value())
    try:
        async with database.session_factory() as session:
            service = AuthService(session, AuthConfig(login_attempts_per_account=3),
                                  CapacityLimiter(2))
            try:
                if payload['mode'] in ('login', 'wrong'):
                    guest = await service.read(None, payload['peer'])
                    result = await service.login(guest.cookie, guest.state.csrf_token,
                        payload['name'],
                        '123456' if payload['mode'] == 'login' else 'wrong', payload['peer'])
                elif payload['mode'] == 'logout':
                    result = await service.logout(payload['cookie'], payload['csrf'])
                else:
                    result = await service.read(payload['cookie'], payload['peer'], admin=True)
                print(json.dumps({'status': 200, 'cookie': result.cookie,
                                  'state': result.state.model_dump(mode='json')}))
            except AuthFailure as exc:
                print(json.dumps({'status': exc.status, 'code': exc.code}))
    finally:
        await database.close()
asyncio.run(run())
"""

    def start(mode: str, **values: Any) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert process.stdin is not None
        process.stdin.write(json.dumps({"mode": mode, "name": name, "peer": peer, **values}))
        process.stdin.close()
        process.stdin = None
        return process

    def result(process: subprocess.Popen[str]) -> dict[str, Any]:
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, stderr[-1000:]
        return dict(json.loads(stdout))

    created = result(start("login"))
    assert created["status"] == 200
    token = created["cookie"]
    state = result(start("read", cookie=token))
    assert state["status"] == 200 and state["state"]["user"]["username"] == name
    assert (
        result(start("logout", cookie=token, csrf=created["state"]["csrf_token"]))["status"] == 200
    )
    assert result(start("read", cookie=token))["status"] == 401
    # The successful login consumed one of three account attempts. Three racing failures
    # across new processes may perform only two further password checks in this window.
    processes = [start("wrong") for _ in range(3)]
    assert sorted(result(process)["status"] for process in processes) == [401, 401, 429]


def test_login_guard_counts_credentials_and_releases_without_locking_accounts(
    auth_client: tuple[TestClient, Settings, str, str],
) -> None:
    admin, settings, name, _ = auth_client
    signed_in = login(admin, name)
    manager = {"Origin": ORIGIN, "X-CSRF-Token": signed_in["csrf_token"]}
    access = "/v1/admin/access/settings"
    bans = "/v1/admin/access/login-bans"
    state = admin.get(access).json()["data"]
    initial_policy = state["login_guard"]
    policy = {"enabled": True, "max_failures": 2, "window_minutes": 10, "ban_minutes": 15}
    body = {"expected_revision": state["revision"], "login_guard": policy}
    assert admin.patch(access, json=body, headers=manager).status_code == 200
    address = f"2001:db8::{int(uuid4().hex[:4], 16):x}"
    try:
        with TestClient(create_app(settings), client=(address, 40000)) as visitor:
            guest = visitor.get("/v1/auth/session").json()["data"]
            headers = {
                "Origin": ORIGIN,
                "X-CSRF-Token": guest["csrf_token"],
                "X-Forwarded-For": "192.0.2.99",
            }

            def attempt(username: str, password: str = "incorrect") -> Any:
                return visitor.post(
                    "/v1/auth/login",
                    json={"username": username, "password": password},
                    headers=headers,
                )

            assert visitor.get(bans).status_code == 401
            assert (
                visitor.post(
                    "/v1/auth/login",
                    json={"username": name, "password": "123456"},
                    headers={"Origin": ORIGIN},
                ).status_code
                == 403
            )
            assert attempt("absent_" + uuid4().hex).status_code == 401
            assert not admin.get(bans).json()["data"]["items"]
            blocked = attempt("absent_" + uuid4().hex)
            assert blocked.status_code == 429 and blocked.json()["code"] == 42979
            assert 0 < int(blocked.headers["retry-after"]) <= 900
            assert attempt(name, "123456").status_code == 429
            ban = admin.get(bans).json()["data"]["items"]
            assert len(ban) == 1 and ban[0]["address"] == address
            with TestClient(create_app(settings), client=("192.0.2.7", 40000)) as other:
                assert login(other, name)["authenticated"]
            assert (
                admin.post(
                    bans + "/release", json={"address": address}, headers={"Origin": ORIGIN}
                ).status_code
                == 403
            )
            released = admin.post(bans + "/release", json={"address": address}, headers=manager)
            assert released.status_code == 200 and not released.json()["data"]["items"]
            assert attempt(name, "123456").status_code == 200
    finally:
        revision = admin.get(access).json()["data"]["revision"]
        assert (
            admin.patch(
                access,
                json={"expected_revision": revision, "login_guard": initial_policy},
                headers=manager,
            ).status_code
            == 200
        )


def test_login_guard_rolling_window_expiry_and_concurrent_workers(
    auth_client: tuple[TestClient, Settings, str, str],
) -> None:
    from app.core.runtime import Runtime
    from app.modules.auth.accounts_schemas import LoginGuardPolicy
    from app.modules.auth.login_guard import LoginBans
    from app.modules.auth.service import AuthFailure

    _, settings, _, _ = auth_client

    async def exercise() -> None:
        runtime = Runtime.create(settings)
        epoch = uuid4().int
        a, b = LoginBans(runtime, epoch), LoginBans(runtime, epoch)
        ip = "192.0.2.12"
        policy = LoginGuardPolicy(enabled=True, max_failures=3, window_minutes=1, ban_minutes=1)
        try:
            await runtime.redis.zadd(a.failures(ip), {"expired": 1})
            await a.failed(ip, policy)
            assert await runtime.redis.zcard(a.failures(ip)) == 1
            outcomes = await asyncio.gather(
                a.failed(ip, policy), b.failed(ip, policy), return_exceptions=True
            )
            assert sum(isinstance(outcome, AuthFailure) for outcome in outcomes) == 1
            with pytest.raises(AuthFailure) as blocked:
                await b.check(ip)
            assert blocked.value.code == 42979
            until = await runtime.redis.zscore(a.bans, ip)
            with pytest.raises(AuthFailure):
                await a.failed(ip, policy)
            assert await runtime.redis.zscore(a.bans, ip) == until
            await runtime.redis.zadd(a.bans, {ip: 1})
            await b.check(ip)
            assert (await a.listing()).total == 0
        finally:
            await runtime.redis.delete(a.bans, a.failures(ip))
            await runtime.close()

    asyncio.run(exercise())


def test_login_guard_counts_active_second_factor_failures_only(
    auth_client: tuple[TestClient, Settings, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    admin, settings, name, _ = auth_client
    monkeypatch.setenv(settings.auth.totp_master_key_env, "t" * 43)
    actor = login(admin, name)
    manager = {"Origin": ORIGIN, "X-CSRF-Token": actor["csrf_token"]}
    setup = admin.post(
        "/v1/account/two-factor/setup", json={"current_password": "123456"}, headers=manager
    )
    code = totp(setup.json()["data"]["secret"], int(datetime.now(UTC).timestamp()) // 30)
    activated = admin.post("/v1/account/two-factor/activate", json={"code": code}, headers=manager)
    recovery = activated.json()["data"]["recovery_codes"][0]
    endpoint = "/v1/admin/access/settings"
    state = admin.get(endpoint).json()["data"]

    def save(enabled: bool) -> None:
        revision = admin.get(endpoint).json()["data"]["revision"]
        guard = (
            {**state["login_guard"], "enabled": True, "max_failures": 2}
            if enabled
            else state["login_guard"]
        )
        assert (
            admin.patch(
                endpoint,
                json={"expected_revision": revision, "login_guard": guard},
                headers=manager,
            ).status_code
            == 200
        )

    save(True)
    try:
        with TestClient(create_app(settings), client=("198.51.100.87", 40000)) as visitor:
            step = "/v1/auth/login/second-factor"
            guest = visitor.get("/v1/auth/session").json()["data"]
            headers = {"Origin": ORIGIN, "X-CSRF-Token": guest["csrf_token"]}
            for _ in range(2):
                assert (
                    visitor.post(step, json={"code": "not-valid"}, headers=headers).status_code
                    == 401
                )
            pending = login(visitor, name)
            assert pending["mfa_required"]
            headers["X-CSRF-Token"] = pending["csrf_token"]
            for status in (401, 429):
                assert (
                    visitor.post(step, json={"code": "not-valid"}, headers=headers).status_code
                    == status
                )
            assert visitor.post(step, json={"code": recovery}, headers=headers).status_code == 429
            save(False)
            save(True)
            assert visitor.post(step, json={"code": recovery}, headers=headers).status_code == 200
    finally:
        save(False)


def test_login_guard_shares_proxy_resolution_with_existing_ip_throttle(
    auth_client: tuple[TestClient, Settings, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.request_ip import SavedRequestIPPolicy
    from app.modules.auth import login_guard
    from app.modules.auth.accounts_schemas import LoginGuardPolicy

    _, settings, _, _ = auth_client
    settings = settings.model_copy(
        update={"auth": settings.auth.model_copy(update={"login_attempts_per_ip": 1})}
    )
    proxy = "192.0.2.42"
    epoch = uuid4().int

    async def policy(_: AsyncSession) -> tuple[LoginGuardPolicy, int, SavedRequestIPPolicy]:
        return (
            LoginGuardPolicy(enabled=True, max_failures=5, window_minutes=10, ban_minutes=15),
            epoch,
            SavedRequestIPPolicy(source="x-forwarded-for", trusted_proxies=[proxy]),
        )

    monkeypatch.setattr(login_guard, "guard_state", policy)
    with TestClient(create_app(settings), client=(proxy, 40000)) as visitor:
        guest = visitor.get("/v1/auth/session").json()["data"]
        headers = {"Origin": ORIGIN, "X-CSRF-Token": guest["csrf_token"]}

        def fail() -> Any:
            return visitor.post(
                "/v1/auth/login",
                json={"username": "absent_" + uuid4().hex, "password": "incorrect"},
                headers=headers,
            )

        assert fail().status_code == 503
        for _ in range(2):
            headers["X-Forwarded-For"] = f"2001:db8::{int(uuid4().hex[:4], 16):x}"
            assert fail().status_code == 401
            assert fail().json()["code"] == 42901
