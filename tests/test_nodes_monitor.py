"""The operations console keeps its own access boundary during storage outages."""

from secrets import token_urlsafe

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import NodesMonitorConfig, Settings
from app.core.runtime import Runtime
from app.modules.auth.security import hash_password
from app.plugins.nodes_monitor.plugin import mount_nodes_monitor
from app.plugins.nodes_monitor.security import COOKIE_NAME
from tests.test_http_envelopes import assert_envelope

ORIGIN = "http://127.0.0.1:8001"
PASSWORD = "isolated monitor password"


def test_monitor_requires_separate_credentials_and_loads_without_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = token_urlsafe(32)
    monkeypatch.setenv("EVERUNFOLD_NODES_SESSION_SECRET", secret)
    settings = Settings.model_validate(
        {
            "BACKEND_BASE_URL": ORIGIN,
            "database": {"url": "postgresql+asyncpg://test@127.0.0.1:1/test"},
            "redis": {"url": "redis://127.0.0.1:1"},
            "nodes_monitor": {"enabled": True, "password_hash": hash_password(PASSWORD)},
            "frontends": {
                "web-main": {
                    "base_url": "https://site.example.test",
                    "nextjs_to_fastapi_token_env": "INBOUND_TOKEN",
                    "fastapi_to_nextjs_token_env": "OUTBOUND_TOKEN",
                }
            },
        }
    )
    app = FastAPI()
    mount_nodes_monitor(app, settings)
    # HTTP handlers can still log in and report an outage when dependencies refuse connections.
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 5000)) as client:
        runtime = Runtime.create(settings)
        app.state.runtime = runtime
        try:
            login_page = client.get("/_nodes")
            assert 'data-mode="login"' in login_page.text
            assert "no-store" in login_page.headers["Cache-Control"]
            assert "web-main" not in login_page.text
            assert (
                client.get(
                    "/_nodes/status", headers={"Cookie": "everunfold_session=admin"}
                ).status_code
                == 401
            )
            assert_envelope(client.get("/_nodes/query-cache?hours=1"), 401)
            assert_envelope(client.get("/_nodes/sync-access?minutes=invalid"), 401)
            assert_envelope(client.get("/_nodes/status"), 401)
            assert_envelope(client.get("/_nodes/workspace-domain"), 401)
            assert_envelope(client.post("/_nodes/workspace-domain", json={}), 401)
            assert_envelope(client.post("/_nodes/manage", json={}), 401)
            assert_envelope(client.post("/_nodes/login", data={"password": PASSWORD}), 403)
            assert (
                client.post(
                    "/_nodes/login", data={"password": "wrong"}, headers={"Origin": ORIGIN}
                ).status_code
                == 401
            )
            success = client.post(
                "/_nodes/login",
                data={"password": PASSWORD},
                headers={"Origin": ORIGIN},
                follow_redirects=False,
            )
            assert success.status_code == 303
            assert "HttpOnly" in success.headers["Set-Cookie"]
            assert "Path=/_nodes" in success.headers["Set-Cookie"]
            assert 'data-mode="dashboard"' in client.get("/_nodes").text
            assert "前端公开地址" not in client.get("/_nodes").text
            assert "此节点的内部接收器 URL" in client.get("/_nodes").text
            value = client.get("/_nodes/status").json()["data"]
            assert value["api"] == "online"
            assert value["database"] == value["redis"] == "unavailable"
            assert not value["history_available"]
            assert value["nodes"][0]["id"] == "web-main"
            assert not value["nodes"][0]["sync"]
            assert secret not in str(value)
            response = client.get("/_nodes/query-cache?hours=1")
            assert response.status_code == 200
            assert "no-store" in response.headers["Cache-Control"]
            report = response.json()["data"]
            assert report["hours"] == 1
            assert report["metrics_status"] == "unavailable"
            assert_envelope(client.get("/_nodes/query-cache?hours=48"), 422)
            assert_envelope(client.get("/_nodes/sync-access?minutes=invalid"), 422)
            unavailable = client.get("/_nodes/sync-access?minutes=15")
            assert_envelope(unavailable, 503)
            assert "no-store" in unavailable.headers["Cache-Control"]
            assert_envelope(
                client.post("/_nodes/manage", headers={"Origin": ORIGIN}, content="wrong"), 415
            )
            assert_envelope(client.post("/_nodes/manage", headers={"Origin": ORIGIN}, json={}), 422)
            path = "/_nodes/workspace-domain"
            assert_envelope(client.get(path), 503)
            assert_envelope(
                client.post(path, json={}, headers={"Origin": "https://other.example"}), 403
            )
            assert_envelope(client.post(path, content="x", headers={"Origin": ORIGIN}), 415)
            assert_envelope(client.post(path, json={}, headers={"Origin": ORIGIN}), 422)
            assert client.post("/_nodes/logout", headers={"Origin": ORIGIN}).status_code == 200
            assert COOKIE_NAME not in client.cookies
            assert client.get("/_nodes/status").status_code == 401
        finally:
            assert client.portal is not None
            client.portal.call(runtime.close)


def test_monitor_config_rejects_plaintext_and_disallows_nonloopback_http() -> None:
    with pytest.raises(ValidationError, match="valid password hash"):
        NodesMonitorConfig.model_validate({"password_hash": "plaintext"})
    with pytest.raises(ValidationError, match="requires HTTPS or loopback HTTP"):
        Settings.model_validate(
            {
                "database": {"url": "postgresql+asyncpg://test@127.0.0.1/test"},
                "redis": {"url": "redis://127.0.0.1"},
                "nodes_monitor": {
                    "enabled": True,
                    "origin": "http://ops.example.test",
                    "password_hash": hash_password(PASSWORD),
                },
            }
        )


def test_monitor_behind_tls_proxy_uses_only_its_configured_socket_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    origin = "https://ops.example.test"
    monkeypatch.setenv("EVERUNFOLD_NODES_SESSION_SECRET", token_urlsafe(32))
    settings = Settings.model_validate(
        {
            "database": {"url": "postgresql+asyncpg://test@127.0.0.1/test"},
            "redis": {"url": "redis://127.0.0.1"},
            "nodes_monitor": {
                "enabled": True,
                "origin": origin,
                "password_hash": hash_password(PASSWORD),
                "trusted_tls_proxy_ips": ["192.0.2.10"],
            },
        }
    )
    assert settings.auth.cookie_secure
    assert settings.media_base_url == "/media"
    assert settings.application_query_url == ""
    app = FastAPI()
    mount_nodes_monitor(app, settings)
    headers = {"X-Forwarded-Proto": "https", "Origin": origin}
    with TestClient(app, base_url="http://ops.example.test", client=("192.0.2.11", 5000)) as direct:
        assert direct.get("/_nodes", headers=headers).status_code == 404
    with TestClient(app, base_url="http://ops.example.test", client=("192.0.2.10", 5000)) as proxy:
        assert proxy.get("/_nodes").status_code == 404
        assert proxy.get("/_nodes", headers=headers).status_code == 200
        response = proxy.post("/_nodes/login", data={"password": PASSWORD}, headers=headers)
        assert response.history[0].status_code == 303
        assert "Secure" in response.history[0].headers["Set-Cookie"]


def test_published_url_overrides_a_console_origin_saved_by_old_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    published = "https://api.example.test"
    monkeypatch.setenv("EVERUNFOLD_NODES_SESSION_SECRET", token_urlsafe(32))
    settings = Settings.model_validate(
        {
            "BACKEND_BASE_URL": published,
            "database": {"url": "postgresql+asyncpg://test@127.0.0.1/test"},
            "redis": {"url": "redis://127.0.0.1"},
            "nodes_monitor": {
                "enabled": True,
                "origin": ORIGIN,
                "password_hash": hash_password(PASSWORD),
                "trusted_tls_proxy_ips": ["192.0.2.10"],
            },
        }
    )
    app = FastAPI()
    mount_nodes_monitor(app, settings)
    with TestClient(app, base_url="http://api.example.test", client=("192.0.2.10", 5000)) as client:
        headers = {"X-Forwarded-Proto": "https", "Origin": published}
        page = client.get("/_nodes", headers=headers, follow_redirects=False)
        assert page.status_code == 200
        assert "location" not in page.headers
        login = client.post(
            "/_nodes/login", data={"password": PASSWORD}, headers=headers, follow_redirects=False
        )
        assert login.status_code == 303
        assert login.headers["location"] == "/_nodes"
        assert "Secure" in login.headers["set-cookie"]
        redirect = client.get("/_nodes", headers={"Host": "127.0.0.1:8001"}, follow_redirects=False)
        assert redirect.headers["location"] == published + "/_nodes"
    settings.nodes_monitor.enabled = False
    disabled = FastAPI()
    mount_nodes_monitor(disabled, settings)
    with TestClient(disabled) as client:
        assert client.get("/_nodes").status_code == 404


def test_private_pairing_form_needs_no_public_url_and_validates_transport() -> None:
    from app.plugins.nodes_monitor.deployment_schemas import DeploymentNodeChange

    body = {
        "action": "add",
        "node_id": "web-main",
        "expected_revision": 0,
        "registration": {"enabled": True},
        "connection": {
            "settings_receiver_url": "http://everunfold-frontend:3000",
            "allow_private_http": True,
        },
    }
    command = DeploymentNodeChange.model_validate(body)
    assert command.registration is not None
    assert command.registration.base_url == ""
    assert "base_url" not in command.registration.model_fields_set
    for connection in [
        {"settings_receiver_url": "http://everunfold-frontend:3000"},
        {"settings_receiver_url": "http://public.example.test", "allow_private_http": True},
        {"settings_receiver_url": "https://name:secret@receiver.example.test"},
        {"settings_receiver_url": "https://receiver.example.test/api"},
        {"settings_receiver_url": "https://receiver.example.test\n"},
    ]:
        with pytest.raises(ValidationError):
            DeploymentNodeChange.model_validate({**body, "connection": connection})


def test_live_credential_override_is_node_scoped_and_keeps_other_direction(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.modules.settings.node_registry import NodeBinding
    from app.plugins.nodes_monitor.deployment_schemas import DeploymentNodeChange
    from app.plugins.nodes_monitor.management import edit_binding

    master = token_urlsafe(32)
    incoming, outgoing, updated = (token_urlsafe(32) for _ in range(3))
    monkeypatch.setenv(test_settings.auth.application_master_key_env, master)
    monkeypatch.setenv("NODE_TEST_IN", incoming)
    monkeypatch.setenv("NODE_TEST_OUT", outgoing)
    previous = NodeBinding(
        settings_receiver_url="https://old-receiver.example.test",
        nextjs_to_fastapi_token_env="NODE_TEST_IN",
        fastapi_to_nextjs_token_env="NODE_TEST_OUT",
    )
    command = DeploymentNodeChange.model_validate(
        {
            "action": "edit",
            "node_id": "web-east",
            "expected_revision": 2,
            "registration": {"enabled": True},
            "connection": {"settings_receiver_url": "https://new-receiver.example.test"},
            "credentials": {"inbound": updated},
            "allowed_peer_ips": ["192.0.2.10"],
        }
    )
    binding = edit_binding(test_settings, command, {"web-east": previous})
    assert binding is not None
    assert updated not in binding.model_dump_json()
    assert binding.allowed_peer_ips == ["192.0.2.10"]
    assert binding.settings_receiver_url == "https://new-receiver.example.test"
    assert binding.token(test_settings, "web-east", "inbound") == updated
    assert binding.token(test_settings, "web-east", "outbound") == outgoing
    assert binding.token(test_settings, "web-west", "inbound") == ""
    monkeypatch.setenv(test_settings.auth.application_master_key_env, token_urlsafe(32))
    assert binding.token(test_settings, "web-east", "inbound") == ""
