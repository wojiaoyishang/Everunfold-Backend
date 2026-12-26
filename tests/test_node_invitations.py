"""Two API workers share invitations without persisting raw credentials."""

import asyncio
import base64
import json
import os
import secrets
import subprocess
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient
from redis import Redis, RedisError
from sqlalchemy import select

from app.core.config import Settings
from app.core.database import Base
from app.core.runtime import Runtime
from app.modules.auth.models import AuthAuditEvent
from app.modules.auth.security import hash_password
from app.modules.content.models import SiteSettings
from app.modules.settings.models import SettingsDeliveryEvent
from app.modules.settings.node_registry import read_directory
from app.plugins.nodes_monitor.invitations import TTL
from app.plugins.nodes_monitor.plugin import mount_nodes_monitor
from tests.test_auth_http_processes import free_port

ORIGIN = "http://127.0.0.1:8001"
PREFIX = "/_nodes/invitations/"
HEADERS = {"Origin": ORIGIN}


@pytest.fixture
def invitation_redis(tmp_path: Path) -> Iterator[str]:
    binary = os.environ.get("EVERUNFOLD_TEST_REDIS_SERVER")
    if not binary:
        pytest.skip("set EVERUNFOLD_TEST_REDIS_SERVER to run isolated Redis")
    port = free_port()
    url = f"redis://127.0.0.1:{port}/0"
    process = subprocess.Popen(
        [binary, "--bind", "127.0.0.1", "--port", str(port), "--save", "", "--appendonly", "no"],
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
    )
    try:
        with Redis.from_url(url) as redis:
            for _ in range(100):
                try:
                    if redis.ping():
                        break
                except RedisError:
                    time.sleep(0.02)
            else:
                pytest.fail("local Redis failed to start")
        yield url
    finally:
        process.terminate()
        process.wait(timeout=5)


Clients = tuple[AsyncClient, AsyncClient, Runtime, str]


@pytest.fixture
async def clients(
    test_settings: Settings,
    disposable_postgres: str,
    invitation_redis: str,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Clients]:
    monkeypatch.setenv("EVERUNFOLD_NODES_SESSION_SECRET", secrets.token_urlsafe(32))
    monkeypatch.setenv(test_settings.auth.application_master_key_env, secrets.token_urlsafe(32))
    password = secrets.token_urlsafe(24)
    settings = Settings.model_validate(
        {
            "BACKEND_BASE_URL": ORIGIN,
            "database": {"url": disposable_postgres},
            "redis": {"url": invitation_redis, "namespace_scope": "test-invitations"},
            "nodes_monitor": {
                "enabled": True,
                "password_hash": hash_password(password),
                "planned_frontends": ["web-main", "web-remote", "web-extra"],
            },
        }
    )
    workers = [Runtime.create(settings), Runtime.create(settings)]

    def client(runtime: Runtime) -> AsyncClient:
        application = FastAPI()
        mount_nodes_monitor(application, settings)
        application.state.runtime = runtime
        return AsyncClient(
            transport=ASGITransport(app=application, client=("127.0.0.1", 5000)),
            base_url=ORIGIN,
        )

    db = workers[0].database
    try:
        async with db.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with db.session() as session, session.begin():
            session.add(
                SiteSettings(
                    id=1,
                    data={
                        "name": "Test site",
                        "description": "",
                        "author": "Admin",
                        "avatar_url": "",
                        "hero_url": "",
                        "hero_title": "Everunfold",
                        "hero_subtitle": "",
                        "notice": "",
                        "navigation": [],
                    },
                )
            )
        async with client(workers[0]) as console, client(workers[1]) as setup:
            yield console, setup, workers[0], password
    finally:
        for worker in workers:
            await worker.close()


@pytest.mark.anyio
async def test_invite_api(clients: Clients) -> None:
    console, setup, runtime, password = clients
    db, settings = runtime.database, runtime.settings
    create = {"node_id": "web-remote"}
    assert (await setup.post(PREFIX + "create", json=create)).status_code == 401
    login = await console.post("/_nodes/login", data={"password": password}, headers=HEADERS)
    assert login.status_code == 303
    assert (await console.post(PREFIX + "create", json=create)).status_code == 403

    async def admin(action: str, body: dict[str, str]) -> dict[str, str]:
        response = await console.post(PREFIX + action, json=body, headers=HEADERS)
        assert "no-store" in response.headers["cache-control"]
        assert response.status_code == 200, response.text
        result: dict[str, str] = response.json()["data"]
        return result

    invitation = await admin("create", create)
    assert (await console.post(PREFIX + "create", json=create, headers=HEADERS)).status_code == 409
    assert time.time() < int(invitation["expires_at"]) <= time.time() + TTL
    review = {"invitation_id": invitation["invitation_id"]}
    request = {
        "code": invitation["code"],
        "receiver_url": "http://10.0.0.21:3000",
        "site_url": "https://blog.example.com",
    }
    assert (await setup.post(PREFIX + "submit", json=request, headers=HEADERS)).status_code == 403
    responses = await asyncio.gather(
        setup.post(PREFIX + "submit", json=request),
        console.post(PREFIX + "submit", json=request),
    )
    assert sum(r.is_success for r in responses) == 1
    ticket = next(r.json()["data"] for r in responses if r.is_success)
    inspect = await admin("status", review)
    assert inspect["state"] == "pending" and inspect["fingerprint"] == ticket["fingerprint"]
    assert "proof" not in inspect and "proof_digest" not in inspect and "code" not in inspect
    poll = {**review, "proof": ticket["proof"]}
    assert (await setup.post(PREFIX + "poll", json=poll)).json()["data"] == {"state": "pending"}
    assert (await setup.post(PREFIX + "approve", json=review)).status_code == 401
    approve = {**review, "fingerprint": ticket["fingerprint"]}
    assert (
        await console.post(PREFIX + "approve", json=approve, headers=HEADERS)
    ).status_code == 422
    approval = {**approve, "allow_private_http": True, "allowed_peer_ips": ["10.0.0.21"]}
    wrong = {**approval, "fingerprint": "0000-0000-0000"}
    assert (await console.post(PREFIX + "approve", json=wrong, headers=HEADERS)).status_code == 409
    approved = await console.post(PREFIX + "approve", json=approval, headers=HEADERS)
    assert approved.json()["data"]["state"] == "approved" and "tokens" not in approved.text
    forged = {**poll, "proof": secrets.token_urlsafe(32)}
    assert (await setup.post(PREFIX + "poll", json=forged)).status_code == 410
    responses = await asyncio.gather(
        setup.post(PREFIX + "poll", json=poll), console.post(PREFIX + "poll", json=poll)
    )
    assert sum(r.is_success for r in responses) == 1, [r.status_code for r in responses]
    assert (await setup.post(PREFIX + "poll", json=poll)).status_code == 410
    bundle = json.loads(
        base64.b64decode(next(r.json()["data"]["connection"] for r in responses if r.is_success))
    )
    assert bundle["format"] == "everunfold-node-connection/v1"
    assert bundle["backend_public_url"] == ORIGIN and bundle["node_id"] == "web-remote"
    assert (await console.post(PREFIX + "create", json=create, headers=HEADERS)).status_code == 409
    async with db.session() as session:
        directory = await read_directory(session, settings)
        target = directory.targets["web-remote"]
        assert target.enabled and target.settings_receiver_url == request["receiver_url"]
        assert target.allowed_peer_ips == ["10.0.0.21"]
        assert (
            target.token(settings, "web-remote", "inbound") == bundle["tokens"]["inbound"]["value"]
        )
        assert (
            target.token(settings, "web-remote", "outbound")
            == bundle["tokens"]["outbound"]["value"]
        )
        assert bundle["tokens"]["inbound"]["value"] != bundle["tokens"]["outbound"]["value"]
        assert await session.scalar(select(SettingsDeliveryEvent.node_id)) == "web-remote"
        audit = await session.scalar(select(AuthAuditEvent))
        assert audit and audit.details["actor"] == "node_invitation"
        redacted = str(audit.details) + str(target.model_dump())
        async for key in runtime.redis.scan_iter(match="*node-invitation*"):
            redacted += str(key) + str(await runtime.redis.dump(key))
        for secret in (
            request["code"],
            ticket["proof"],
            bundle["tokens"]["inbound"]["value"],
            bundle["tokens"]["outbound"]["value"],
        ):
            assert secret not in redacted
    extra = await admin("create", {"node_id": "web-extra"})
    submission = {**request, "code": extra["code"]}
    proof = (await setup.post(PREFIX + "submit", json=submission)).json()["data"]["proof"]
    identifier = {"invitation_id": extra["invitation_id"]}
    await admin("revoke", identifier)
    assert (
        await setup.post(PREFIX + "poll", json={**identifier, "proof": proof})
    ).status_code == 410
    expired = await admin("create", {"node_id": "web-expired"})
    async for key in runtime.redis.scan_iter(match="*:" + expired["invitation_id"]):
        await runtime.redis.delete(key)
    assert (
        await setup.post(PREFIX + "submit", json={**request, "code": expired["code"]})
    ).status_code == 410
    for _ in range(25):
        last = await setup.post(PREFIX + "submit", json=request)
    assert last.status_code == 429 and last.headers["retry-after"] == "60"


@pytest.mark.anyio
async def test_independent_invitations_across_workers(clients: Clients) -> None:
    console, setup, runtime, password = clients
    assert (await setup.get("/_nodes/invitations")).status_code == 401
    await console.post("/_nodes/login", data={"password": password}, headers=HEADERS)

    async def overview() -> dict[str, Any]:
        response = await console.get("/_nodes/invitations")
        assert response.is_success and "no-store" in response.headers["cache-control"]
        result: dict[str, Any] = response.json()["data"]
        return result

    nodes = ["web-main", "web-remote"]
    assert (await overview())["planned_frontends"] == [*nodes, "web-extra"]
    created = await asyncio.gather(
        *(
            console.post(PREFIX + "create", json={"node_id": node}, headers=HEADERS)
            for node in [*nodes, "web-extra", "web-extra"]
        )
    )
    assert sorted(item.status_code for item in created) == [200, 200, 200, 409]
    invites = {i.json()["data"]["node_id"]: i.json()["data"] for i in created if i.is_success}
    assert not (await overview())["planned_frontends"]
    old = {"invitation_id": invites["web-extra"]["invitation_id"]}
    assert (await console.post(PREFIX + "revoke", json=old, headers=HEADERS)).is_success
    again = await console.post(PREFIX + "create", json={"node_id": "web-extra"}, headers=HEADERS)
    assert again.is_success
    # A stale tab must not release the replacement invitation for this ID.
    await console.post(PREFIX + "revoke", json=old, headers=HEADERS)
    assert (
        await console.post(PREFIX + "create", json={"node_id": "web-extra"}, headers=HEADERS)
    ).status_code == 409
    replacement = again.json()["data"]["invitation_id"]
    async for key in runtime.redis.scan_iter(match="*:" + replacement):
        await runtime.redis.delete(key)
    assert (await overview())["planned_frontends"] == ["web-extra"]

    submitted = await asyncio.gather(
        *(
            setup.post(
                PREFIX + "submit",
                json={
                    "code": invites[node]["code"],
                    "site_url": "https://blog.example.com",
                    "receiver_url": f"http://10.0.0.{index}:3000",
                },
            )
            for index, node in enumerate(nodes, start=10)
        )
    )
    tickets = [response.json()["data"] for response in submitted]
    snapshot = await overview()
    assert {item["node_id"] for item in snapshot["invitations"]} == set(nodes)
    for ticket in tickets:
        assert ticket["proof"] not in str(snapshot)
        assert invites[ticket["node_id"]]["code"] not in str(snapshot)
    wrong = {"invitation_id": tickets[0]["invitation_id"], "fingerprint": tickets[1]["fingerprint"]}
    assert (await console.post(PREFIX + "approve", json=wrong, headers=HEADERS)).status_code == 409
    for index, ticket in enumerate(tickets, start=10):
        approval = {
            "invitation_id": ticket["invitation_id"],
            "fingerprint": ticket["fingerprint"],
            "allowed_peer_ips": [f"10.0.0.{index}"],
            "allow_private_http": True,
        }
        assert (await console.post(PREFIX + "approve", json=approval, headers=HEADERS)).is_success
        if index == 10:
            states = {item["node_id"]: item["state"] for item in (await overview())["invitations"]}
            assert states == {"web-main": "approved", "web-remote": "pending"}

    results = await asyncio.gather(
        *(
            worker.post(
                PREFIX + "poll",
                json={"invitation_id": ticket["invitation_id"], "proof": ticket["proof"]},
            )
            for ticket, worker in zip(tickets, (setup, console), strict=True)
        )
    )
    assert [result.status_code for result in results] == [200, 200]
    assert await overview() == {"invitations": [], "planned_frontends": ["web-extra"]}
    async with runtime.database.session() as session:
        directory = await read_directory(session, runtime.settings)
    assert directory.revision == 2 and set(directory.targets) == set(nodes)
    secrets_seen = set()
    for index, result in enumerate(results):
        bundle = json.loads(base64.b64decode(result.json()["data"]["connection"]))
        node = nodes[index]
        assert bundle["node_id"] == node
        target = directory.targets[node]
        assert target.settings_receiver_url == f"http://10.0.0.{index + 10}:3000"
        assert target.allowed_peer_ips == [f"10.0.0.{index + 10}"]
        for direction in ("inbound", "outbound"):
            value = bundle["tokens"][direction]["value"]
            assert value == target.token(runtime.settings, node, direction)
            secrets_seen.add(value)
    assert len(secrets_seen) == 4
