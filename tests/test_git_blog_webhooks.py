import asyncio
import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from sqlalchemy import select
from starlette.requests import Request

from app.core.config import Settings
from app.core.database import Database
from app.core.runtime import Runtime
from app.modules.auth.models import User
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.plugin_sdk import PluginRequestContext
from app.plugins.git_blog_sync import api
from app.plugins.git_blog_sync.config import PLUGIN_ID, SaveRule
from app.plugins.git_blog_sync.models import SyncRule
from app.plugins.git_blog_sync.rules import save
from app.plugins.git_blog_sync.webhooks import MAX_BODY, accepts, verify

SECRET = "fixture-only-webhook-password"
PAYLOAD = (
    b'{"ref":"refs/heads/main","repository":{"full_name":"Org/Repo"},"after":"' + b"f" * 40 + b'"}'
)


def github_headers(body: bytes, event: str = "push") -> dict[str, str]:
    return {
        "x-github-event": event,
        "x-github-delivery": "test-delivery-id",
        "x-hub-signature-256": "sha256="
        + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest(),
        "content-type": "application/json",
    }


def test_provider_auth_and_source_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    github = github_headers(PAYLOAD)
    notice = verify("github", SECRET, github, PAYLOAD)
    assert accepts(notice, "github", "org/repo", "main")
    assert not accepts(notice, "github", "other/repo", "main")
    assert not accepts(notice, "github", "org/repo", "other")
    with pytest.raises(AuthFailure) as mismatch:
        verify("github", SECRET, github, PAYLOAD + b" ")
    assert mismatch.value.status == 403
    with pytest.raises(AuthFailure):
        verify("github", SECRET, {"x-gitee-token": SECRET}, PAYLOAD)
    with pytest.raises(AuthFailure):
        verify("gitee", SECRET, github, PAYLOAD)
    now = 1800000000
    monkeypatch.setattr("app.plugins.git_blog_sync.webhooks.time.time", lambda: now)
    stamp = str(now * 1000)
    signed = base64.b64encode(
        hmac.digest(SECRET.encode(), (stamp + "\n" + SECRET).encode(), "sha256")
    ).decode()
    gitee = {"x-gitee-event": "Push Hook", "x-gitee-token": signed, "x-gitee-timestamp": stamp}
    assert accepts(verify("gitee", SECRET, gitee, PAYLOAD), "gitee", "org/repo", "main")
    monkeypatch.setattr("app.plugins.git_blog_sync.webhooks.time.time", lambda: now + 301)
    with pytest.raises(AuthFailure):
        verify("gitee", SECRET, gitee, PAYLOAD)
    plain = {"x-gitee-token": SECRET, "x-gitee-event": "Push Hook"}
    assert accepts(verify("gitee", SECRET, plain, PAYLOAD), "gitee", "org/repo", "main")
    pwd_body = json.dumps({**json.loads(PAYLOAD), "password": SECRET}).encode()
    assert accepts(
        verify("gitee", SECRET, {"x-gitee-event": "Push Hook"}, pwd_body),
        "gitee",
        "org/repo",
        "main",
    )
    for data in (
        {"deleted": True},
        {"after": "0" * 40},
        {"after": "bad"},
        {"ref": "refs/tags/main"},
    ):
        body = json.dumps({**json.loads(PAYLOAD), **data}).encode()
        assert not accepts(
            verify("github", SECRET, github_headers(body), body), "github", "org/repo", "main"
        )


def request(body: bytes, headers: dict[str, str]) -> Request:
    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "query_string": b"",
            "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        },
        receive,
    )


@pytest.mark.anyio
async def test_hook_bounds() -> None:
    with pytest.raises(AuthFailure) as too_large:
        await api.bounded_body(request(b"x" * (MAX_BODY + 1), {"content-type": "application/json"}))
    assert too_large.value.status == 413
    with pytest.raises(AuthFailure) as media:
        await api.bounded_body(request(b"{}", {"content-type": "text/html"}))
    assert media.value.status == 415


@pytest.mark.anyio
async def test_rule_credentials_admission_and_durable_queue(
    disposable_postgres: str, test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = test_settings.model_copy(
        update={
            "database": test_settings.database.model_copy(
                update={"url": type(test_settings.database.url)(disposable_postgres)}
            )
        }
    )
    monkeypatch.setenv(settings.auth.application_master_key_env, Fernet.generate_key().decode())
    config = Config(str(Path("migrations/alembic.ini").resolve()))
    config.attributes["settings"] = settings
    await asyncio.to_thread(command.upgrade, config, "head")
    db = Database(disposable_postgres)
    identity, user_id = uuid4(), uuid4()
    values = SaveRule.model_validate(
        {
            "revision": 0,
            "provider": "github",
            "repository": "Org/Repo",
            "branch": "main",
            "paths": ["docs/**/*.md", "!docs/private/**"],
            "enabled": True,
            "webhook_secret": SECRET,
            "access_token": "test-only-token",
        }
    )
    runtime = cast(Runtime, SimpleNamespace(settings=settings))
    try:
        async with db.session() as ses, ses.begin():
            user = User(
                id=user_id,
                username="repo-writer",
                display_name="Owner",
                password_hash="-",
                role="admin",
                active=True,
                created_at=datetime.now(UTC),
            )
            ses.add(user)
            await ses.flush()
            actor = Actor.browser(user)
            saved = await save(ses, settings, actor, identity, values)
            assert saved.revision == 1 and saved.status == "queued" and saved.secret_configured
            assert SECRET not in saved.model_dump_json()
        async with db.session() as ses, ses.begin():
            row = await ses.get(SyncRule, identity)
            assert row and row.secret_ciphertext and SECRET not in row.secret_ciphertext
            assert row.token_ciphertext and "test-only-token" not in row.token_ciphertext
            ctx = PluginRequestContext(PLUGIN_ID, runtime, ses, None)
            denied_actor = Actor(user_id, "reader", "Reader", "user", {})
            with pytest.raises(AuthFailure) as denied:
                await save(ses, settings, denied_actor, identity, values)
            assert denied.value.status == 403
            first = await api.webhook(identity, request(PAYLOAD, github_headers(PAYLOAD)), ctx)
            assert first.status_code == 202 and json.loads(first.body)["data"]["status"] == "queued"
            again = await api.webhook(identity, request(PAYLOAD, github_headers(PAYLOAD)), ctx)
            assert json.loads(again.body)["data"]["status"] == "duplicate"
            other = PAYLOAD.replace(b"heads/main", b"heads/nope")
            skipped = await api.webhook(identity, request(other, github_headers(other)), ctx)
            assert json.loads(skipped.body)["data"]["status"] == "ignored"
            ping = await api.webhook(identity, request(b"{}", github_headers(b"{}", "ping")), ctx)
            assert json.loads(ping.body)["data"]["status"] == "ping"
        async with db.session() as ses, ses.begin():
            row = await ses.scalar(select(SyncRule).where(SyncRule.id == identity))
            assert row and row.generation == 2 and len(row.deliveries) == 1
            with pytest.raises(AuthFailure) as dup:
                await save(ses, settings, actor, uuid4(), values)
            assert dup.value.status == 409
            await ses.rollback()
        async with db.session() as ses, ses.begin():
            moved = values.model_copy(
                update={
                    "repository": "elsewhere/repo",
                    "revision": 1,
                    "enabled": False,
                    "access_token": None,
                    "webhook_secret": None,
                }
            )
            response = await save(ses, settings, actor, identity, moved)
            assert not response.token_configured and not response.secret_configured
            with pytest.raises(AuthFailure) as disabled:
                await api.webhook(
                    identity,
                    request(PAYLOAD, github_headers(PAYLOAD)),
                    PluginRequestContext(PLUGIN_ID, runtime, ses, None),
                )
            assert disabled.value.status == 404
    finally:
        await db.close()


@pytest.mark.anyio
async def test_worker_fences_changed_rules_and_preserves_concurrent_push(
    disposable_postgres: str, test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import text

    from app.plugins.git_blog_sync import worker
    from app.plugins.git_blog_sync.rules import enqueue
    from app.plugins.git_blog_sync.sync import SyncResult

    settings = test_settings.model_copy(
        update={
            "database": test_settings.database.model_copy(
                update={"url": type(test_settings.database.url)(disposable_postgres)}
            )
        }
    )
    monkeypatch.setenv(settings.auth.application_master_key_env, Fernet.generate_key().decode())
    migration = Config(str(Path("migrations/alembic.ini").resolve()))
    migration.attributes["settings"] = settings
    await asyncio.to_thread(command.upgrade, migration, "head")
    db, identity, owner = Database(disposable_postgres), uuid4(), uuid4()
    action = "push"
    active = True

    async def available(_session):
        return {PLUGIN_ID} if active else set()

    async def import_snapshot(session, _settings, source, actor):
        assert actor.id == owner and source.id == identity and source.access_token is None
        await session.execute(text("INSERT INTO sync_marker VALUES (1)"))
        if action in {"push", "disable"}:
            async with db.session() as external, external.begin():
                rule = await external.get(SyncRule, identity, with_for_update=True)
                assert rule
                if action == "push":
                    enqueue(rule)
                else:
                    rule.enabled = False
                    rule.revision += 1
                    rule.status = "idle"
        return SyncResult("f" * 40, created=1, updated=0, unchanged=2, conflicts=("notes.md",))

    monkeypatch.setattr(worker, "available", available)
    monkeypatch.setattr(worker, "synchronize", import_snapshot)
    try:
        async with db.session() as ses, ses.begin():
            await ses.execute(text("CREATE TABLE sync_marker (id integer)"))
            user = User(
                id=owner,
                username="writer",
                display_name="Editor",
                password_hash="-",
                role="admin",
                active=True,
                created_at=datetime.now(UTC),
            )
            ses.add(user)
            await ses.flush()
            await save(
                ses,
                settings,
                Actor.browser(user),
                identity,
                SaveRule.model_validate(
                    {
                        "revision": 0,
                        "provider": "gitee",
                        "repository": "test/notes",
                        "branch": "main",
                        "paths": ["README.md"],
                        "enabled": True,
                        "webhook_secret": SECRET,
                    }
                ),
            )
        async with db.session() as ses, ses.begin():
            assert (await worker.reconcile_one(ses, settings))["created"] == 1
        async with db.session() as ses, ses.begin():
            row = await ses.get(SyncRule, identity)
            assert row and row.status == "queued" and row.generation == 2
            action = "success"
            result = await worker.reconcile_one(ses, settings)
            assert result == {
                "processed": 1,
                "created": 1,
                "updated": 0,
                "unchanged": 2,
                "conflicts": 1,
            }
            assert row.status == "synced" and row.last_error and row.last_synced_commit == "f" * 40
            enqueue(row)
        async with db.session() as ses, ses.begin():
            action = "disable"
            assert await worker.reconcile_one(ses, settings) == {"processed": 0}
        async with db.session() as ses, ses.begin():
            row = await ses.get(SyncRule, identity)
            assert row and not row.enabled and row.status == "idle"
            # The disabled mid-flight import rolled back the sample content mutation.
            assert await ses.scalar(text("SELECT count(*) FROM sync_marker")) == 2
            active = False
            assert await worker.reconcile_one(ses, settings) == {"processed": 0}
    finally:
        await db.close()
