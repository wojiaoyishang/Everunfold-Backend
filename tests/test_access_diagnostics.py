"""Rejected requests explain deployment errors only in protected process logs."""

import asyncio
import json
import logging
from secrets import token_urlsafe
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core import access_diagnostics
from app.core.config import InternalAuthConfig, Settings
from app.core.process_logging import RuntimeLogFormatter
from app.core.runtime import Runtime
from app.entrypoints.api import create_app
from app.modules.auth.security import hash_password
from app.modules.settings import extensions_router, sync_access
from app.modules.settings.node_registry import NodeBinding
from app.plugins.nodes_monitor.plugin import mount_nodes_monitor


def events(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    return [
        json.loads(record.getMessage().split("[Everunfold access] ", 1)[1])
        for record in caplog.records
        if "[Everunfold access] " in record.getMessage()
    ]


def test_monitor_logs_effective_grants_and_proxy_failure_without_credentials(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    access_diagnostics._recent.clear()
    caplog.set_level(logging.INFO, logger=access_diagnostics.logger.name)
    secret = token_urlsafe(32)
    monkeypatch.setenv("EVERUNFOLD_NODES_SESSION_SECRET", secret)
    values = test_settings.model_dump()
    values["auth"]["cookie_secure"] = True
    values.update(
        BACKEND_BASE_URL="https://api.example.test",
        nodes_monitor={
            "enabled": True,
            "password_hash": hash_password("isolated console password"),
            "trusted_tls_proxy_ips": ["192.0.2.10"],
        },
        internal_auth={"allowed_peer_ips": ["192.0.2.0/24"]},
    )
    settings = Settings.model_validate(values)
    app = FastAPI()
    mount_nodes_monitor(app, settings)
    assert events(caplog)[0]["allowed_peer_ips"] == ["192.0.2.0/24"]
    with TestClient(app, base_url="http://api.example.test", client=("192.0.2.11", 2)) as client:
        for _ in range(2):
            response = client.get(
                "/_nodes?password=private-query",
                headers={"X-Forwarded-Proto": "https", "Cookie": "secret-cookie"},
            )
            assert response.status_code == 404
            assert "peer_ip" not in response.text
    rejected = [event for event in events(caplog) if event["code"] == "monitor_proxy_untrusted"]
    assert len(rejected) == 1
    assert rejected[0]["peer_ip"] == "192.0.2.11"
    assert rejected[0]["trusted_tls_proxy_ips"] == ["192.0.2.10"]
    with TestClient(app, base_url="http://api.example.test", client=("192.0.2.10", 2)) as client:
        assert client.get("/_nodes").status_code == 404
        assert events(caplog)[-1]["code"] == "monitor_https_required"
        assert client.get("/_nodes", headers={"X-Forwarded-Proto": "https"}).status_code == 200
    for private in (secret, "private-query", "secret-cookie", "isolated console password"):
        assert private not in caplog.text
    settings.nodes_monitor.enabled = False
    mount_nodes_monitor(FastAPI(), settings)
    assert events(caplog)[-1]["code"] == "monitor_disabled"


@pytest.mark.parametrize(
    ("code", "peer", "registered", "enabled", "token", "supplied"),
    [
        ("peer_not_allowed", "198.51.100.2", True, True, "private-token", "Bearer private-token"),
        ("token_missing", "127.0.0.1", True, True, "private-token", ""),
        ("node_not_registered", "127.0.0.1", False, True, "private-token", "Bearer private-token"),
        ("node_disabled", "127.0.0.1", True, False, "private-token", "Bearer private-token"),
        ("token_unconfigured", "127.0.0.1", True, True, "", "Bearer private-token"),
        ("token_mismatch", "127.0.0.1", True, True, "private-token", "Bearer wrong-token"),
    ],
)
def test_inventory_rejections_distinguish_node_state_ip_and_tokens(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: str,
    peer: str,
    registered: bool,
    enabled: bool,
    token: str,
    supplied: str,
) -> None:
    access_diagnostics._recent.clear()
    target = NodeBinding(
        base_url="https://web.example.test",
        enabled=enabled,
        nextjs_to_fastapi_token_env="DIAGNOSTIC_TEST_TOKEN",
        fastapi_to_nextjs_token_env="DIAGNOSTIC_REVERSE_TOKEN",
    )
    settings = test_settings.model_copy(
        update={"internal_auth": InternalAuthConfig(allowed_peer_ips=["127.0.0.1/32"])}
    )
    monkeypatch.setenv("DIAGNOSTIC_TEST_TOKEN", token)
    caplog.set_level(logging.INFO, logger="uvicorn.error.everunfold.http")
    sync_id = str(uuid4())
    record = AsyncMock()
    monkeypatch.setattr(sync_access, "record", record)
    monkeypatch.setattr(
        extensions_router,
        "read_targets",
        AsyncMock(return_value={"web": target} if registered else {}),
    )
    with TestClient(create_app(settings), client=(peer, 2)) as client:
        response = client.post(
            "/internal/extensions/web?key=private-query",
            headers={
                "Authorization": supplied,
                "X-Forwarded-For": "127.0.0.1",
                "X-Everunfold-Sync-Id": sync_id,
            },
            json={"private": "private-body"},
        )
    assert response.status_code == 403
    assert response.json()["code"] == 40320
    assert code not in response.text
    diagnostic = events(caplog)[-1]
    assert diagnostic["code"] == code
    assert diagnostic["peer_ip"] == peer
    assert diagnostic["node_id"] == "web"
    assert diagnostic["sync_request_id"] == sync_id == response.headers["x-everunfold-sync-id"]
    denial_record = next(
        r
        for r in caplog.records
        if "[Everunfold access]" in r.getMessage() and code in r.getMessage()
    )
    assert sync_id in RuntimeLogFormatter().format(denial_record)
    http_record = next(r for r in caplog.records if hasattr(r, "http_access"))
    access = getattr(http_record, "http_access", {})
    assert access["sync_request_id"] == sync_id
    assert access["sync_operation"] == "internal_extensions"
    assert access["reason_code"] == code and access["error_code"] == 40320
    record.assert_awaited_once()
    assert record.await_args is not None
    visit: sync_access.SyncVisit = record.await_args.args[1]
    assert (visit.peer_ip, visit.reason_code, visit.status, visit.error_code) == (
        peer,
        code,
        403,
        40320,
    )
    assert visit.token_check == {"token_missing": "missing", "token_mismatch": "mismatch"}.get(
        code, "unchecked"
    )
    assert access["token_check"] == visit.token_check and record.await_args.args[2] == sync_id
    for private in ("private-query", "private-token", "wrong-token", "private-body"):
        assert private not in caplog.text
        assert private not in visit.model_dump_json()
        assert private not in json.dumps(access)


def test_sync_visit_group_keeps_latest_id_across_mixed_worker_versions(
    test_settings: Settings,
) -> None:
    payload = sync_access.SyncVisit(
        operation="internal_node_sync",
        node_id="web",
        peer_ip="127.0.0.1",
        token_check="matched",
        reason_code="sync_queued",
    ).model_dump_json()
    sync_id = str(uuid4())
    old = f"{uuid4().hex}:{payload}".encode()
    fresh = f"{uuid4().hex}/{sync_id}:{payload}".encode()
    retry = f"{uuid4().hex}/{sync_id}:{payload}".encode()
    runtime = Mock(spec=Runtime, settings=test_settings)
    for newest_first, latest in (([retry, fresh, old], sync_id), ([old, retry, fresh], None)):
        runtime.redis.zrevrangebyscore = AsyncMock(
            return_value=[(v, 100 - i) for i, v in enumerate(newest_first)]
        )
        report = asyncio.run(sync_access.read_sync_access(runtime, 15))
        assert report.request_count == report.accepted_count == 3
        assert report.group_count == 1 and report.groups[0].count == 3
        assert report.groups[0].latest_sync_request_id == latest


@pytest.mark.anyio
async def test_node_presence_keeps_only_successful_authenticated_socket_peers(test_settings):
    runtime = Mock(settings=test_settings)
    runtime.settings.nodes_monitor.enabled = False
    pipe = MagicMock()
    pipe.execute = AsyncMock()
    runtime.redis.pipeline.return_value = MagicMock()
    runtime.redis.pipeline.return_value.__aenter__ = AsyncMock(return_value=pipe)
    runtime.redis.pipeline.return_value.__aexit__ = AsyncMock(return_value=False)
    visit = sync_access.SyncVisit(
        operation="internal_extensions",
        node_id="web",
        peer_ip="2001:db8::25",
        token_check="matched",
    )
    await sync_access.record(runtime, visit)
    key = sync_access.peer_key(runtime, "web")
    pipe.set.assert_called_once_with(key, "2001:db8::25", ex=sync_access.RETENTION_SECONDS)
    pipe.zadd.assert_not_called()
    await sync_access.record(runtime, visit.model_copy(update={"status": 403}))
    await sync_access.record(runtime, visit.model_copy(update={"token_check": "mismatch"}))
    assert pipe.set.call_count == 1
    runtime.redis.mget = AsyncMock(return_value=[b"2001:db8::25", None])
    assert await sync_access.recent_peer_ips(runtime, ["web", "other"]) == {"web": "2001:db8::25"}
    runtime.redis.mget.side_effect = TimeoutError
    assert await sync_access.recent_peer_ips(runtime, ["web"]) == {}
