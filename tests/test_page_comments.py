"""Real page comment admission, applied snapshots and protected read boundaries."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import asyncpg  # type: ignore[import-untyped]
import pytest
from fastapi.testclient import TestClient
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.core.config import load_settings
from app.core.database import Database
from app.core.redis_keys import redis_key
from app.entrypoints.api import create_app
from app.modules.auth.bootstrap import seed_admin
from app.modules.auth.models import User
from app.modules.captcha.comments import SubmitComment
from app.modules.content.models import SiteSettings
from app.modules.content.repository import ContentRepository
from app.modules.content.service import PublicContentService
from app.modules.notifications.service import NotificationService
from app.modules.pages.availability import stage_shared_frontend_plugins
from app.modules.pages.schemas import PageManifest
from app.modules.settings.delivery import delivery_payload
from app.modules.settings.extensions_schemas import ExtensionInventory
from app.modules.settings.extensions_service import install_inventory
from app.modules.settings.models import FrontendNodeRegistry, NodePolicy, SettingsDeliveryEvent
from app.modules.settings.node_plugin_schemas import NodePluginPolicy
from app.modules.settings.node_registry import deployment_directory
from app.modules.settings.schemas import CachePolicy, NodeSiteOverrides, SavePolicy
from app.modules.settings.service import SettingsService
from tests.test_accounts import (
    ORIGIN,
    PASSWORD,
    TEMPORARY,
    AccountsTest,
    create_user,
    headers,
    signed_in,
)
from tests.test_managed_pages import body
from tests.test_settings_processes import toml_text

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def comments(tmp_path: Path) -> Iterator[AccountsTest]:
    if os.environ.get("RUN_DATABASE_TESTS") != "1":
        pytest.skip("Dedicated PostgreSQL test database required")
    fixture = Path(os.environ.get("TEST_CONFIG_FILE", ROOT / "config.test.local.toml"))
    original = load_settings(fixture)
    original_url = make_url(original.database.url.get_secret_value())
    assert original_url.database == "everunfold_test"
    name = "everunfold_pagecomments_test_" + uuid4().hex[:12]
    raw = tomllib.loads(fixture.read_text())
    raw["database"]["url"] = original_url.set(database=name).render_as_string(hide_password=False)
    raw["redis"]["namespace_scope"] = "test-pagecomments-" + uuid4().hex
    raw["media"] = {"uploads_path": str(tmp_path / "uploads")}
    config_file = tmp_path / "backend.local.toml"
    config_file.write_text(toml_text(raw))
    env = dict(os.environ)
    env.pop("DATABASE_URL", None)
    env.pop("REDIS_URL", None)
    settings = load_settings(config_file)
    try:
        initialized = subprocess.run(
            [sys.executable, "init.database.py", "--config", str(config_file)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=40,
        )
        assert initialized.returncode == 0, "Isolated page-comment database initialization failed"
        username = "pagecomments_" + uuid4().hex
        asyncio.run(seed_admin(settings, username, PASSWORD))
        with ExitStack() as stack:
            peer = "page-comments-" + uuid4().hex
            client = stack.enter_context(TestClient(create_app(settings), client=(peer, 50000)))
            client.headers["Origin"] = ORIGIN
            signed_in(client, username)
            yield AccountsTest(settings, username, client, stack, peer)
    finally:

        async def clean() -> None:
            redis = Redis.from_url(settings.redis.url.get_secret_value())
            try:
                keys = [key async for key in redis.scan_iter(match=settings.redis_prefix + "*")]
                if keys:
                    await redis.delete(*keys)
            finally:
                await redis.aclose()
            connection = await asyncpg.connect(
                original_url.set(database="postgres", drivername="postgresql").render_as_string(
                    hide_password=False
                )
            )
            try:
                await connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            finally:
                await connection.close()

        asyncio.run(clean())


def snapshot(ctx: AccountsTest) -> dict[str, Any]:
    async def read() -> dict[str, Any]:
        database = Database(ctx.settings.database.url.get_secret_value())
        try:
            async with database.session_factory() as session:
                return (
                    await PublicContentService(ContentRepository(session)).snapshot()
                ).model_dump(mode="json")
        finally:
            await database.close()

    return asyncio.run(read())


def save(
    ctx: AccountsTest, row: dict[str, Any], *, apply: bool = True, **value: Any
) -> dict[str, Any]:
    response = ctx.root.post(
        "/v1/admin/pages/save",
        json={
            "id": row["id"],
            "operation_id": str(uuid4()),
            "expected_revision": row["revision"],
            "apply": apply,
            "value": {**row["value"], **value},
        },
        headers=headers(ctx.root),
    )
    assert response.status_code == 200, response.text
    return dict(response.json()["data"])


def registered(
    ctx: AccountsTest, *, comments_open: bool, existing_id: str | None = None
) -> dict[str, Any]:
    identity = "test.people"
    manifest = PageManifest.model_validate(
        {
            "pages": [
                {
                    "id": identity,
                    "title": "Code page",
                    "version": "1.0.0",
                    "path": "/people",
                    "comments_open": comments_open,
                }
            ]
        }
    )

    async def install() -> None:
        database = Database(ctx.settings.database.url.get_secret_value())
        try:
            async with database.session_factory() as session:
                site = await session.get(SiteSettings, 1)
                assert site
                for node in ctx.settings.frontends:
                    policy = await session.get(NodePolicy, node)
                    if policy is None:
                        policy = NodePolicy(
                            node_id=node,
                            revision=2,
                            data=CachePolicy(
                                plugins=NodePluginPolicy(enabled=[identity])
                            ).model_dump(mode="json"),
                        )
                        session.add(policy)
                    inventory = ExtensionInventory.model_validate(
                        {
                            "pages": manifest.model_dump(mode="json"),
                            "plugins": [
                                {
                                    "id": identity,
                                    "title": "People",
                                    "build": "a" * 64,
                                    "page_ids": [identity],
                                }
                            ],
                            "management": {
                                "source_epoch": site.source_epoch,
                                "server_allowed": [],
                                "expected_workers": 1,
                                "workers": [
                                    {
                                        "count": 1,
                                        "revision": policy.revision,
                                        "enabled": [identity],
                                        "services": [],
                                        "builds": {identity: "a" * 64},
                                    }
                                ],
                            },
                        }
                    )
                    await install_inventory(session, ctx.settings, node, inventory)
        finally:
            await database.close()

    asyncio.run(install())
    if existing_id:
        response = ctx.root.get("/v1/admin/pages/" + existing_id)
    else:
        response = ctx.root.post(
            "/v1/admin/pages/save",
            json={
                **body(ctx, path="/people", html="", comments_open=comments_open),
                "type_id": identity,
            },
            headers=headers(ctx.root),
        )
    assert response.status_code == 200, response.text
    return dict(response.json()["data"])


def custom(ctx: AccountsTest, **value: Any) -> dict[str, Any]:
    response = ctx.root.post(
        "/v1/admin/pages/save",
        json={**body(ctx, enabled=True, **value), "apply": True},
        headers=headers(ctx.root),
    )
    assert response.status_code == 200, response.text
    return dict(response.json()["data"])


def comment(page_id: str, **values: Any) -> dict[str, Any]:
    return {
        "operation_id": str(uuid4()),
        "client_id": str(uuid4()),
        "content_id": page_id,
        "author": "Reader",
        "body": "A real page comment",
        **values,
    }


def approve(ctx: AccountsTest, operation_id: str) -> None:
    response = ctx.root.post(
        "/v1/admin/comments/moderate",
        json={
            "operation_id": str(uuid4()),
            "items": [{"id": operation_id, "revision": 1}],
            "action": "approve",
        },
        headers=headers(ctx.root),
    )
    assert response.status_code == 200, response.text


def test_comment_fingerprint_preserves_existing_plain_submission() -> None:
    request = SubmitComment.model_validate(comment(str(uuid4())))
    # Receipts produced before comment formatting hashed the same fields in this order.
    previous = json.dumps(
        {
            "operation_id": str(request.operation_id),
            "content_id": str(request.content_id),
            "client_id": str(request.client_id),
            "parent_id": None,
            "author": request.author,
            "body": request.body,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    excluded = {"captcha", "read_receipt"}
    assert request.model_dump_json(exclude=excluded) == previous
    assert request.model_copy(update={"format": "markdown"}).model_dump_json(exclude=excluded) != (
        previous
    )
    assert (
        request.model_copy(update={"website": "https://example.org/"}).model_dump_json(
            exclude=excluded
        )
        != previous
    )


def test_discussion_policy_admits_filters_and_publishes(comments: AccountsTest) -> None:
    ctx = comments
    target = custom(ctx)
    member = create_user(ctx)
    reader = ctx.client()
    signed_in(reader, member["username"], TEMPORARY)
    submit = "/v1/reader/comments"
    settings = "/v1/admin/settings/discussion"
    defaults = ctx.root.get(settings).json()["data"]
    assert defaults == {
        "revision": 1,
        "allow_guest_comments": True,
        "auto_approve_previously_approved": False,
        "moderation_link_threshold": 0,
        "moderation_keywords": [],
        "blocked_keywords": [],
    }
    assert reader.get(settings).status_code == 403
    desired = {
        **defaults,
        "allow_guest_comments": False,
        "auto_approve_previously_approved": True,
        "moderation_keywords": [" ＲＥＶＩＥＷ ", "review"],
        "blocked_keywords": ["forbidden"],
        "moderation_link_threshold": 2,
    }
    result = ctx.root.patch(settings, json=desired, headers=headers(ctx.root))
    assert result.status_code == 200, result.text
    assert result.json()["data"]["moderation_keywords"] == ["ＲＥＶＩＥＷ"]
    assert ctx.root.patch(settings, json=desired, headers=headers(ctx.root)).status_code == 409
    public = reader.get("/v1/reader/discussion")
    assert public.headers["cache-control"] == "private, no-store"
    assert public.json()["data"] == {"allow_guest_comments": False}
    guest_headers, member_headers = {"Origin": ORIGIN}, headers(reader)
    guest = ctx.client().post(submit, json=comment(target["id"]), headers=guest_headers)
    assert guest.status_code == 403 and guest.json()["code"] == 40389
    assert "_discussion_private" not in json.dumps(snapshot(ctx))

    async def prove_mailbox(*, complete: bool) -> None:
        database = Database(ctx.settings.database.url.get_secret_value())
        try:
            async with database.session_factory() as session:
                user = await session.get(User, UUID(member["id"]))
                assert user is not None
                user.email = "member@example.org"
                user.email_verified_at = datetime.now(UTC) if complete else None
                user.email_reviewed_at = None if complete else datetime.now(UTC)
                await session.commit()
        finally:
            await database.close()

    def post(**values: Any) -> dict[str, Any]:
        response = reader.post(submit, json=comment(target["id"], **values), headers=member_headers)
        assert response.status_code == 200, response.text
        return dict(response.json()["data"])

    first = post(body="Needs a first approval")
    assert first["status"] == "pending" and "comment" not in first
    approve(ctx, first["id"])
    asyncio.run(prove_mailbox(complete=False))
    assert post(body="Administrator-reviewed address")["status"] == "pending"

    asyncio.run(prove_mailbox(complete=True))
    queued = post(body="Please rEvIeW this")
    assert queued["status"] == "pending"
    assert post(body="[site](https://example.com)", website="https://example.org")["status"] == (
        "pending"
    )
    blocked_payload = comment(target["id"], body="This has ＦＯＲＢＩＤＤＥＮ terms")
    blocked = reader.post(submit, json=blocked_payload, headers=member_headers)
    assert blocked.status_code == 422 and blocked.json()["code"] == 42288
    unsafe = reader.post(
        submit, json=comment(target["id"], website="javascript:alert(1)"), headers=member_headers
    )
    assert unsafe.status_code == 422 and unsafe.json()["code"] == 42289

    payload = comment(
        target["id"],
        body="An **approved** Markdown reply",
        format="markdown",
        website="HTTPS://Example.ORG",
        parent_id=first["id"],
        author="This untrusted name is ignored",
    )
    before = snapshot(ctx)["generation"]
    submitted = reader.post(submit, json=payload, headers=member_headers)
    assert submitted.status_code == 200, submitted.text
    receipt = submitted.json()["data"]
    assert receipt["status"] == "approved"
    assert receipt["comment"]["author"] == member["display_name"]
    assert receipt["comment"]["format"] == "markdown"
    assert receipt["comment"]["website"] == "https://example.org/"
    assert receipt["comment"]["parent_id"] == first["id"]
    retry = reader.post(submit, json=payload, headers=member_headers)
    assert retry.status_code == 200 and retry.json()["data"] == receipt
    current = snapshot(ctx)
    assert current["generation"] == before + 1
    assert receipt["comment"] in current["comments"][target["id"]]
    assert set(message["id"] for message in current["comments"][target["id"]]) == {
        first["id"],
        receipt["id"],
    }


def test_account_receives_approved_reply_once_in_private_inbox(comments: AccountsTest) -> None:
    ctx = comments
    target = custom(ctx)
    member = create_user(ctx)
    reader = ctx.client()
    signed_in(reader, member["username"], TEMPORARY)
    preferences = "/v1/account/notifications/preferences"
    assert reader.get(preferences).json()["data"] == {"comment_reply_email": False}
    assert (
        reader.patch(
            preferences, json={"comment_reply_email": True}, headers=headers(reader)
        ).status_code
        == 422
    )
    submission = comment(target["id"], author="Untrusted client label")
    route = "/v1/reader/comments"
    assert reader.post(route, json=submission, headers=headers(reader)).status_code == 200
    assert ctx.root.post(route, json=submission).status_code == 409
    approve(ctx, submission["operation_id"])
    reply = comment(target["id"], parent_id=submission["operation_id"])
    assert ctx.root.post(route, json=reply, headers=headers(ctx.root)).status_code == 200

    async def dispatch() -> None:
        db = Database(ctx.settings.database.url.get_secret_value())
        try:
            async with db.session_factory() as session:
                await NotificationService(session, ctx.settings).dispatch_events()
        finally:
            await db.close()

    inbox = "/v1/account/notifications/inbox"
    asyncio.run(dispatch())
    assert reader.get(inbox).json()["data"]["items"] == []
    approve(ctx, reply["operation_id"])
    for action, revision in [("reject", 2), ("approve", 3)]:
        response = ctx.root.post(
            "/v1/admin/comments/moderate",
            json={
                "operation_id": str(uuid4()),
                "items": [{"id": reply["operation_id"], "revision": revision}],
                "action": action,
            },
            headers=headers(ctx.root),
        )
        assert response.status_code == 200, response.text
    asyncio.run(dispatch())
    items = reader.get(inbox).json()["data"]["items"]
    href = target["value"]["path"] + "#comment-" + reply["operation_id"]
    assert [item["href"] for item in items] == [href]
    assert all(item["href"] != href for item in ctx.root.get(inbox).json()["data"]["items"])
    public_comments = snapshot(ctx)["comments"][target["id"]]
    assert public_comments[0]["author"] == member["display_name"]
    assert all("author_user_id" not in item for item in public_comments)


@pytest.mark.parametrize("source", ["custom", "registered"])
def test_page_comment_switch_applies_only_with_published_snapshot(
    comments: AccountsTest, source: str
) -> None:
    ctx = comments
    row = custom(ctx) if source == "custom" else registered(ctx, comments_open=False)
    if source == "registered":
        assert not row["value"]["comments_open"]
        row = save(ctx, row, enabled=True)
        denied = ctx.root.post("/v1/reader/comments", json=comment(row["id"]))
        assert denied.status_code == 403
        row = save(ctx, row, comments_open=True)
    else:
        assert row["value"]["comments_open"]
    if source == "registered":
        # Refreshing plugin defaults must not undo the administrator's applied choice.
        assert registered(ctx, comments_open=False, existing_id=row["id"])["value"]["comments_open"]
    request = comment(row["id"])
    accepted = ctx.root.post("/v1/reader/comments", json=request)
    assert accepted.status_code == 200, accepted.text
    assert ctx.root.post("/v1/reader/comments", json=request).status_code == 200
    pending = ctx.root.get(f"/v1/contents/{row['id']}/comments").json()["data"]
    assert pending["items"] == []
    approve(ctx, request["operation_id"])
    row = save(ctx, row, apply=False, comments_open=False)
    assert not row["value"]["comments_open"]
    public = next(page for page in snapshot(ctx)["pages"] if page["id"] == row["id"])
    assert public["comments_open"]
    assert ctx.root.post("/v1/reader/comments", json=request).status_code == 200
    row = save(ctx, row)
    assert not next(page for page in snapshot(ctx)["pages"] if page["id"] == row["id"])[
        "comments_open"
    ]
    for payload in (
        request,
        comment(row["id"]),
        comment(row["id"], parent_id=request["operation_id"]),
    ):
        denied = ctx.root.post("/v1/reader/comments", json=payload)
        assert denied.status_code == 403 and denied.json()["code"] == 40388
    visible = ctx.root.get(f"/v1/contents/{row['id']}/comments", params={"page_size": 1})
    assert visible.status_code == 200, visible.text
    assert visible.json()["data"]["total"] == 1
    assert visible.json()["data"]["items"][0]["id"] == request["operation_id"]
    assert len(snapshot(ctx)["comments"][row["id"]]) == 1
    for page, expected in ((1, 1), (2, 0)):
        paged = ctx.root.post(
            "/v1/reader/page-comments",
            json={"id": row["id"], "page": page, "page_size": 1},
        )
        assert paged.status_code == 200, paged.text
        assert paged.json()["data"]["total"] == 1
        assert len(paged.json()["data"]["items"]) == expected


def unlock(ctx: AccountsTest, page_id: str) -> dict[str, Any]:
    client_id = str(uuid4())
    challenge = ctx.root.post(
        "/v1/reader/captcha/challenge",
        json={"action": "read", "content_id": page_id, "client_id": client_id},
    )
    assert challenge.status_code == 200, challenge.text
    data = challenge.json()["data"]

    async def solve() -> None:
        redis = Redis.from_url(ctx.settings.redis.url.get_secret_value())
        try:
            key = redis_key(ctx.settings, "captcha", "challenge", data["challenge_id"])
            raw = await redis.get(key)
            assert raw
            stored = json.loads(raw)
            stored["digest"] = hashlib.sha256((stored["salt"] + "ABCDE").encode()).hexdigest()
            await redis.set(key, json.dumps(stored), ex=180)
        finally:
            await redis.aclose()

    asyncio.run(solve())
    response = ctx.root.post(
        "/v1/reader/access-page",
        json={
            "id": page_id,
            "captcha": {
                "challenge_id": data["challenge_id"],
                "client_id": client_id,
                "answer": "abcde",
            },
        },
    )
    assert response.status_code == 200, response.text
    return dict(response.json()["data"])


def test_protected_comments_require_current_read_receipt_even_on_retry(
    comments: AccountsTest,
) -> None:
    ctx = comments
    row = custom(ctx, captcha_read="required")
    request = comment(row["id"])
    assert ctx.root.post("/v1/reader/comments", json=request).status_code == 403
    opened = unlock(ctx, row["id"])
    request["read_receipt"] = opened["read_receipt"]
    assert ctx.root.post("/v1/reader/comments", json=request).status_code == 200
    assert (
        ctx.root.post("/v1/reader/comments", json={**request, "read_receipt": ""}).status_code
        == 403
    )
    approve(ctx, request["operation_id"])
    assert ctx.root.get(f"/v1/contents/{row['id']}/comments").status_code == 404
    assert ctx.root.post("/v1/reader/page-comments", json={"id": row["id"]}).status_code == 403
    assert row["id"] not in snapshot(ctx)["comments"]
    assert unlock(ctx, row["id"])["unlocked_comments"][0]["id"] == request["operation_id"]
    paged = ctx.root.post(
        "/v1/reader/page-comments",
        json={"id": row["id"], "read_receipt": request["read_receipt"], "page_size": 1},
    )
    assert paged.status_code == 200 and paged.json()["data"]["total"] == 1
    assert paged.json()["data"]["items"][0]["id"] == request["operation_id"]
    with TestClient(create_app(ctx.settings), client=("different-peer", 50001)) as outsider:
        wrong_peer = outsider.post(
            "/v1/reader/page-comments",
            json={"id": row["id"], "read_receipt": request["read_receipt"]},
            headers={"Origin": ORIGIN},
        )
        assert wrong_peer.status_code == 403
    other = custom(ctx, path="/another-protected", captcha_read="required")
    assert (
        ctx.root.post(
            "/v1/reader/page-comments",
            json={"id": other["id"], "read_receipt": request["read_receipt"]},
        ).status_code
        == 403
    )
    row = save(ctx, row, comments_open=False)
    closed = unlock(ctx, row["id"])
    assert not closed["comments_open"] and len(closed["unlocked_comments"]) == 1
    assert (
        ctx.root.post(
            "/v1/reader/page-comments",
            json={"id": row["id"], "read_receipt": opened["read_receipt"]},
        ).status_code
        == 403
    )
    assert (
        ctx.root.post(
            "/v1/reader/page-comments",
            json={"id": row["id"], "read_receipt": closed["read_receipt"]},
        ).json()["data"]["total"]
        == 1
    )
    assert ctx.root.post("/v1/reader/comments", json=request).status_code == 403
    row = save(ctx, row, comments_open=True)
    # Applying a new generation invalidates the old unlock proof, including idempotent retries.
    assert ctx.root.post("/v1/reader/comments", json=request).status_code == 403
    request["read_receipt"] = unlock(ctx, row["id"])["read_receipt"]
    assert ctx.root.post("/v1/reader/comments", json=request).status_code == 200
    save(ctx, row, enabled=False)
    assert ctx.root.post("/v1/reader/comments", json=request).status_code == 404
    assert (
        ctx.root.post(
            "/v1/reader/page-comments",
            json={"id": row["id"], "read_receipt": request["read_receipt"]},
        ).status_code
        == 404
    )


def test_disabled_page_plugin_hides_comments_and_blocks_submission_retries(
    comments: AccountsTest,
) -> None:
    ctx = comments
    row = save(ctx, registered(ctx, comments_open=True), enabled=True)
    request = comment(row["id"])
    assert ctx.root.post("/v1/reader/comments", json=request).status_code == 200
    approve(ctx, request["operation_id"])

    node = ctx.root.get("/v1/admin/extensions").json()["data"]["nodes"][0]
    disabled = ctx.root.patch(
        f"/v1/admin/frontend-nodes/{node['node_id']}/plugins/test.people",
        headers=headers(ctx.root),
        json={
            "source_epoch": node["source_epoch"],
            "expected_revision": node["revision"],
            "expected_build": "a" * 64,
            "enabled": False,
        },
    )
    assert disabled.status_code == 200, disabled.text
    assert ctx.root.post("/v1/reader/comments", json=request).status_code == 404
    assert ctx.root.post("/v1/reader/comments", json=comment(row["id"])).status_code == 404
    assert ctx.root.get(f"/v1/contents/{row['id']}/comments").status_code == 404
    assert ctx.root.post("/v1/reader/page-comments", json={"id": row["id"]}).status_code == 404
    current = snapshot(ctx)
    assert row["id"] not in current["comments"]
    assert all(page["id"] != row["id"] for page in current["pages"])
    assert current["unavailable_plugin_page_paths"] == ["/people"]


def test_shared_page_waits_for_all_configured_nodes_and_acknowledged_delivery(
    comments: AccountsTest,
) -> None:
    ctx = comments
    identity = "test.people"
    build = "a" * 64
    primary = next(iter(ctx.settings.frontends))
    secondary = "required-peer"
    definition = {"id": identity, "title": "People", "version": "1.0.0", "path": "/people"}

    async def register_peer(
        worker_revision: int | None = None, *, acknowledge: bool = True
    ) -> None:
        database = Database(ctx.settings.database.url.get_secret_value())
        try:
            async with database.session() as session:
                site = await session.get(SiteSettings, 1)
                assert site
                policy = await session.get(NodePolicy, secondary)
                if policy is None:
                    directory = deployment_directory(ctx.settings)
                    session.add(
                        FrontendNodeRegistry(
                            id=1,
                            revision=1,
                            nodes={
                                key: directory.entries[primary].model_dump()
                                for key in (primary, secondary)
                            },
                            bindings={
                                key: directory.bindings[primary].model_dump()
                                for key in (primary, secondary)
                            },
                        )
                    )
                    policy = NodePolicy(
                        node_id=secondary,
                        revision=2,
                        data=CachePolicy(plugins=NodePluginPolicy(enabled=[identity])).model_dump(
                            mode="json"
                        ),
                    )
                    session.add(policy)
                    await stage_shared_frontend_plugins(
                        SettingsService(session, ctx.settings), site
                    )
                if not acknowledge:
                    await session.commit()
                    return
                await install_inventory(
                    session,
                    ctx.settings,
                    secondary,
                    ExtensionInventory.model_validate(
                        {
                            "pages": {"pages": [definition]},
                            "plugins": [
                                {
                                    "id": identity,
                                    "title": "People",
                                    "build": build,
                                    "page_ids": [identity],
                                }
                            ],
                            "management": {
                                "source_epoch": site.source_epoch,
                                "expected_workers": 1,
                                "server_allowed": [],
                                "workers": [
                                    {
                                        "count": 1,
                                        "revision": worker_revision or policy.revision,
                                        "enabled": [identity],
                                        "services": [],
                                        "builds": {identity: build},
                                    }
                                ],
                            },
                        }
                    ),
                )
        finally:
            await database.close()

    async def receipts() -> tuple[dict[str, str], list[str], tuple[int, int]]:
        database = Database(ctx.settings.database.url.get_secret_value())
        try:
            async with database.session() as session:
                service = SettingsService(session, ctx.settings)
                site = await service.site()
                revisions = (site.generation, site.content_generation)
                deliveries = {
                    (event.resource, event.node_id): event
                    for event in await session.scalars(
                        select(SettingsDeliveryEvent)
                        .where(
                            SettingsDeliveryEvent.source_epoch == site.source_epoch,
                            SettingsDeliveryEvent.resource.in_(
                                ["public-settings", "public-content"]
                            ),
                            SettingsDeliveryEvent.revision.in_(revisions),
                        )
                        .order_by(SettingsDeliveryEvent.revision)
                    )
                }
                deliveries_for = [
                    deliveries[("public-settings", node)] for node in (primary, secondary)
                ]
                capabilities = [
                    event.payload["value"]["shared_frontend_plugins"] for event in deliveries_for
                ]
                assert all(scope == capabilities[0] for scope in capabilities)
                inactive = []
                for node in (primary, secondary):
                    event = deliveries[("public-content", node)]
                    payload = await delivery_payload(session, event)
                    assert payload and payload["node_id"] == node
                    inactive.append(payload["value"].get("unavailable_plugin_page_paths", []))
                assert inactive[0] == inactive[1]
                return capabilities[0], inactive[0], revisions
        finally:
            await database.close()

    # One node can publish a managed page while it is the only configured frontend.
    row = save(ctx, registered(ctx, comments_open=True), enabled=True)
    definition["title"] = "Code page"
    asyncio.run(register_peer(acknowledge=False))
    assert asyncio.run(receipts())[:2] == ({}, ["/people"])
    assert all(page["id"] != row["id"] for page in snapshot(ctx)["pages"])
    # The peer reports the same registration and confirms the installed build.
    asyncio.run(register_peer())
    capabilities, paths, before = asyncio.run(receipts())
    assert capabilities == {identity: build} and not paths
    assert any(page["id"] == row["id"] for page in snapshot(ctx)["pages"])

    async def change_unrelated_policy() -> None:
        database = Database(ctx.settings.database.url.get_secret_value())
        try:
            async with database.session() as session:
                service = SettingsService(session, ctx.settings)
                state = await service.policy(secondary)
                await service.stage_policy(
                    secondary,
                    SavePolicy(
                        expected_revision=state.revision,
                        value=state.value.model_copy(
                            update={"site_overrides": NodeSiteOverrides(notice="unrelated")}
                        ),
                    ),
                    None,
                    site_overrides_change=True,
                )
                await session.commit()
        finally:
            await database.close()

    asyncio.run(change_unrelated_policy())
    asyncio.run(register_peer(worker_revision=2))
    assert asyncio.run(receipts()) == (capabilities, [], before)

    for enabled in (False, True):
        nodes = ctx.root.get("/v1/admin/extensions").json()["data"]["nodes"]
        peer = next(node for node in nodes if node["node_id"] == secondary)
        result = ctx.root.patch(
            f"/v1/admin/frontend-nodes/{secondary}/plugins/{identity}",
            headers=headers(ctx.root),
            json={
                "source_epoch": peer["source_epoch"],
                "expected_revision": peer["revision"],
                "expected_build": build,
                "enabled": enabled,
            },
        )
        assert result.status_code == 200, result.text
        assert all(page["id"] != row["id"] for page in snapshot(ctx)["pages"])
    stale = asyncio.run(receipts())
    assert stale[:2] == ({}, ["/people"])
    asyncio.run(register_peer(worker_revision=2))
    assert asyncio.run(receipts()) == stale
    asyncio.run(register_peer())
    assert asyncio.run(receipts())[:2] == ({identity: build}, [])
    assert any(page["id"] == row["id"] for page in snapshot(ctx)["pages"])


def test_global_comment_switch_preserves_history_and_blocks_every_submitter(
    comments: AccountsTest,
) -> None:
    ctx = comments
    target = custom(ctx)
    member = create_user(ctx)
    reader = ctx.client()
    signed_in(reader, member["username"], TEMPORARY)
    route = "/v1/reader/comments"
    config = "/v1/admin/settings/discussion"

    pending = ctx.client().post(
        route, json=comment(target["id"], body="Keep this comment"), headers={"Origin": ORIGIN}
    )
    assert pending.status_code == 200, pending.text
    approved_id = pending.json()["data"]["id"]
    approve(ctx, approved_id)
    before = ctx.root.get("/v1/admin/settings").json()["data"]
    policy = ctx.root.get(config).json()["data"]
    closed = ctx.root.patch(
        config, json={**policy, "comments_disabled": True}, headers=headers(ctx.root)
    ).json()["data"]
    assert closed["comments_disabled"] is True
    current = ctx.root.get("/v1/admin/settings").json()["data"]
    assert current["revision"] == before["revision"] + 1
    assert current["value"]["comments_disabled"] is True
    assert reader.get("/v1/reader/discussion").json()["data"]["comments_disabled"] is True
    for public, credential in ((ctx.client(), {"Origin": ORIGIN}), (reader, headers(reader))):
        blocked = public.post(route, json=comment(target["id"]), headers=credential)
        assert blocked.status_code == 403 and blocked.json()["code"] == 40391
    assert snapshot(ctx)["comments"][target["id"]][0]["id"] == approved_id
    reopened = ctx.root.patch(
        config, json={**closed, "comments_disabled": False}, headers=headers(ctx.root)
    )
    assert reopened.status_code == 200, reopened.text
    assert not ctx.root.get("/v1/admin/settings").json()["data"]["value"].get("comments_disabled")
    assert (
        ctx.client().post(route, json=comment(target["id"]), headers={"Origin": ORIGIN}).status_code
        == 200
    )


def test_page_injection_endpoints_only_allow_admin_edits_and_private_reads(
    comments: AccountsTest,
) -> None:
    from sqlalchemy import select

    from app.modules.settings.page_injection_schemas import PLUGIN_ID

    ctx = comments
    editor = create_user(ctx)

    async def unlock_test_catalog():
        database = Database(ctx.settings.database.url.get_secret_value())
        try:
            async with database.session_factory() as session:
                row = await session.get(User, UUID(editor["id"]))
                assert row is not None
                row.grants = {"everunfold": {"settings:read": "all", "settings:write": "all"}}
                row.must_change_password = False
                site = await session.scalar(select(SiteSettings))
                assert site is not None
                site.data = {**site.data, "extensions": {"enabled_plugins": [PLUGIN_ID]}}
                await session.commit()
        finally:
            await database.close()

    asyncio.run(unlock_test_catalog())
    member = ctx.client()
    signed_in(member, editor["username"], TEMPORARY)
    configure = "/v1/admin/settings/page-injections"
    runtime = "/v1/admin/page-injections"
    rules = [
        {
            "id": "front",
            "name": "Public",
            "enabled": True,
            "scope": "public",
            "css": "body { color: red; }",
        },
        {
            "id": "private",
            "name": "Private",
            "enabled": True,
            "scope": "admin",
            "javascript": "private-test-sentinel",
        },
    ]
    payload = {"expected_revision": 0, "rules": rules}
    assert ctx.client().get(runtime).status_code == 401
    assert member.get(configure).status_code == 403
    assert member.patch(configure, json=payload, headers=headers(member)).status_code == 403
    result = ctx.root.patch(configure, json=payload, headers=headers(ctx.root))
    assert result.status_code == 200, result.text
    assert ctx.root.patch(configure, json=payload, headers=headers(ctx.root)).status_code == 409
    private = member.get(runtime)
    assert private.status_code == 200, private.text
    assert private.headers["cache-control"] == "private, no-store"
    assert [item["id"] for item in private.json()["data"]["rules"]] == ["private"]
    assert not member.get(runtime + "/account").json()["data"]["rules"]
    projected = member.get("/v1/admin/settings").json()["data"]
    assert [item["id"] for item in projected["value"]["page_injections"]] == ["front"]
    value = projected["value"]
    value["page_injections"] = [{**rules[0], "javascript": "unapproved-source"}]
    value["comments_disabled"] = True
    general = member.patch(
        "/v1/admin/settings",
        json={"expected_revision": projected["revision"], "value": value},
        headers=headers(member),
    )
    assert general.status_code == 200, general.text
    assert "unapproved-source" not in general.text and "private-test-sentinel" not in general.text
    assert not general.json()["data"]["value"].get("comments_disabled")
