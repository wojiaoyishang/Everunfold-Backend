import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient

from app.core.plugins.routes import RoutePolicy
from app.modules.settings import workspace_gateway as gateway
from app.modules.settings.workspace_sessions import WorkspaceGrant, store_grant


class Cache:
    def __init__(self):
        self.values = {}

    async def set(self, key, value, *, ex):
        self.values[key] = value

    async def get(self, key):
        return self.values.get(key)

    async def getdel(self, key):
        return self.values.pop(key, None)

    async def expire(self, key, timeout):
        return key in self.values


def test_private_relay_never_uses_the_browser_host_to_select_a_node(monkeypatch):
    parent = "https://entry.test"
    cache = Cache()
    runtime = SimpleNamespace(
        redis=cache,
        settings=SimpleNamespace(
            redis_prefix="qa:",
            BACKEND_BASE_URL="https://api.test",
            auth=SimpleNamespace(cookie_name="primary"),
        ),
    )
    grant = WorkspaceGrant("b", "epoch", parent, "one", "private-cookie", "pair")

    async def business(req: Request):
        assert req.cookies == {"primary": "private-cookie"}
        assert req.headers["origin"] == parent
        assert "x-workspace-session" not in req.headers
        return JSONResponse({"node": "b"}, headers={"set-cookie": "primary=private-cookie"})

    async def media(req: Request):
        assert not req.cookies and "authorization" not in req.headers
        assert req.scope["workspace_font_media_base"] == "../media"
        return Response("public", headers={"Set-Cookie": "unexpected=1"})

    app = Starlette(
        routes=[
            Route("/v1/admin/frontend-nodes/b/site-overrides", business, methods=["PATCH"]),
            Route("/v1/admin/frontend-nodes/b/media-mirror/progress", business),
            Route("/v1/admin/frontend-nodes/b/media-mirror/full-sync", business, methods=["POST"]),
            Route("/_cdn/origin/media/file", media),
            Route("/v1/fonts.css", media),
        ]
    )
    app.state.plugin_base_routes = tuple(app.routes)
    forwarded = Route("/v1/custom/{item:int}", business)
    local = Route("/v1/admin/local-only", business)
    native = Route("/v1/plugins/testing/native", business)
    app.router.routes.extend((forwarded, local, native))
    app.state.plugin_routes = SimpleNamespace(
        table=SimpleNamespace(
            policies=((forwarded, RoutePolicy(workspace_relay=True)), (local, RoutePolicy()))
        )
    )
    app.state.runtime = runtime
    app.add_middleware(gateway.WorkspaceGateway)
    monkeypatch.setattr(gateway, "current_target", AsyncMock(return_value=object()))

    async def render(scope, receive, send, target, runtime, grant):
        await Response(grant.node + ":" + scope["raw_path"].decode())(scope, receive, send)

    monkeypatch.setattr(gateway, "forward_document", render)

    def ticket():
        return asyncio.run(store_grant(runtime, "ticket", grant))

    with TestClient(app, base_url="http://backend.internal") as client:
        assert (
            client.post(
                gateway.BOOT,
                headers={"origin": "https://other.test", "x-workspace-ticket": ticket()},
            ).status_code
            == 403
        )
        h = {"origin": parent, "x-workspace-ticket": ticket()}
        opened = client.post(gateway.BOOT, headers=h)
        assert opened.status_code == 200 and "set-cookie" not in opened.headers
        session, assets = opened.json()["session"], opened.json()["assets"]
        assert client.post(gateway.BOOT, headers=h).status_code == 403
        h = {"origin": parent, "x-workspace-session": session}
        path = gateway.RELAY + "/v1/admin/frontend-nodes/b/site-overrides"
        assert client.patch(path, headers={**h, "origin": "null"}).status_code == 401
        assert client.patch(path.replace("/b/", "/other/"), headers=h).status_code == 403
        r = client.patch(path, headers=h)
        assert r.json() == {"node": "b"} and "set-cookie" not in r.headers
        root = gateway.RELAY + "/v1/admin/frontend-nodes/"
        for method, suffix in (("GET", "/progress"), ("POST", "/full-sync")):
            operation = "/media-mirror" + suffix
            assert client.request(method, root + "b" + operation, headers=h).status_code == 200
            assert client.request(method, root + "other" + operation, headers=h).status_code == 403
        assert client.get(gateway.RELAY + "/v1/custom/1", headers=h).status_code == 200
        assert client.post(gateway.RELAY + "/v1/custom/1", headers=h).status_code == 403
        assert client.get(gateway.RELAY + local.path, headers=h).status_code == 403
        assert client.get(gateway.RELAY + native.path, headers=h).status_code == 403
        assert client.get(gateway.RELAY + "/admin", headers=h).text == "b:/admin"
        assert client.get(gateway.RELAY + "/internal/status", headers=h).status_code == 403
        assert (
            client.post(gateway.KEEP, headers={**h, "x-workspace-assets": assets}).status_code
            == 204
        )
        base = "/__workspace/assets/" + assets
        assert client.get(base + "/_next/static/chunks/b.js").text == "b:/_next/static/chunks/b.js"
        plugin_file = "/plugin-assets/fixture.remote/preview.svg"
        assert client.get(base + plugin_file).text == "b:" + plugin_file
        assert client.get(base + "/__plugins/admin/files/fixture.remote/preview.svg").text == (
            "b:" + plugin_file
        )
        assert client.head(base + plugin_file).status_code == 200
        assert client.get("/__workspace/assets/" + session + plugin_file).status_code == 401
        assert client.post(base + plugin_file).status_code == 401
        assert client.get(base + "/_next/image?url=https://invalid.test/").status_code == 400
        for path in ("/media/file", "/v1/fonts.css"):
            public = client.get(
                base + path, headers={"cookie": "other=x", "authorization": "Bearer x"}
            )
            assert public.text == "public" and "set-cookie" not in public.headers
            assert "sandbox" in public.headers["content-security-policy"]
        from app.core.process_logging import request_log_path

        assert assets not in (request_log_path(base + "/media/file") or "")
        assert client.get(base + "/v1/auth/session").status_code == 404
        assert (
            client.get(
                gateway.RELAY + "/v1/auth/session", headers={**h, "x-workspace-session": assets}
            ).status_code
            == 401
        )
        assert not any(b"private-cookie" in v for v in cache.values.values())


def test_legacy_deployment_key_is_ignored_without_relaxing_validation():
    from pydantic import ValidationError

    from app.core.config import Settings

    cfg = {
        "database": {"url": "postgresql+asyncpg://test@localhost/test"},
        "redis": {"url": "redis://localhost"},
    }
    assert (
        "admin_workspace_origin"
        not in Settings.model_validate({**cfg, "admin_workspace_origin": "obsolete"}).model_dump()
    )
    with pytest.raises(ValidationError):
        Settings.model_validate({**cfg, "unrecognized_field": True})
