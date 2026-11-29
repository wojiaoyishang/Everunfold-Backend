import asyncio
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.core.runtime import Runtime
from app.core.workspace_address import validate_template, workspace_origin
from app.modules.settings import workspace_gateway as gateway
from app.modules.settings.workspace_sessions import WorkspaceGrant, store_grant


class Cache:
    def __init__(self) -> None:
        self.entries: dict[str, bytes] = {}

    async def set(self, key: str, value: bytes, *, ex: int) -> None:
        self.entries[key] = value

    async def get(self, key: str) -> bytes | None:
        return self.entries.get(key)

    async def getdel(self, key: str) -> bytes | None:
        return self.entries.pop(key, None)


def test_workspace_origins_are_distinct_and_dedicated() -> None:
    template = validate_template("https://{node}.work.example.org:443")
    origins = {
        workspace_origin(template, n, "https://admin.example.org", "user")
        for n in ["web-b", "web_b", "WEB-B", "id-cafe"]
    }
    assert len(origins) == 4
    assert any(x.startswith("https://web-b-") for x in origins)
    assert workspace_origin(template, "web-b", "https://a.example.org", "user") != workspace_origin(
        template, "web-b", "https://c.example.org", "user"
    )
    assert workspace_origin(template, "b", "https://admin.example.org", "one") != workspace_origin(
        template, "b", "https://admin.example.org", "two"
    )
    with pytest.raises(ValueError):
        validate_template("http://{node}.example.org")


def test_browser_handoff_and_scoped_business_api(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = Cache()
    runtime = SimpleNamespace(
        redis=cache,
        settings=SimpleNamespace(
            redis_prefix="qa:",
            auth=SimpleNamespace(cookie_name="primary"),
            BACKEND_BASE_URL="https://api.example.org",
        ),
    )
    parent = "https://admin.example.org"
    origin = workspace_origin("https://{node}.work.example.org", "b", parent, "user")
    grant = WorkspaceGrant("b", "epoch", origin, parent, "user", "primary-secret")

    async def business(request: Request) -> JSONResponse:
        assert request.cookies == {"primary": "primary-secret"}
        assert request.headers["origin"] == parent
        assert "authorization" not in request.headers
        return JSONResponse({"node": "b"}, headers={"Set-Cookie": "primary=hidden"})

    app = Starlette(
        routes=[Route("/v1/admin/frontend-nodes/b/site-overrides", business, methods=["PATCH"])]
    )
    app.state.runtime = runtime
    app.add_middleware(gateway.WorkspaceGateway, template="https://{node}.work.example.org")
    monkeypatch.setattr(gateway, "current_target", AsyncMock(return_value=None))
    ticket = asyncio.run(store_grant(cast(Runtime, runtime), "ticket", grant))
    assert not any(b"primary-secret" in v for v in cache.entries.values())
    with TestClient(app, base_url=origin, follow_redirects=False) as client:
        path = "/v1/admin/frontend-nodes/b/site-overrides"
        form = {"ticket": ticket, "path": "/admin/settings?view=b"}
        assert client.get("/admin").status_code == 401
        response = client.post(gateway.BOOT, data=form, headers={"Origin": parent})
        assert response.status_code == 303 and response.headers["location"] == form["path"]
        assert (
            "HttpOnly" in response.headers["set-cookie"]
            and "primary-secret" not in response.headers["set-cookie"]
        )
        assert client.post(gateway.BOOT, data=form, headers={"Origin": parent}).status_code == 403
        assert (
            client.patch(path, headers={"origin": "https://a.work.example.org"}).status_code == 403
        )
        assert (
            client.patch(path.replace("/b/", "/a/"), headers={"origin": origin}).status_code == 403
        )
        response = client.patch(path, headers={"origin": origin, "authorization": "ignored"})
        assert response.json() == {"node": "b"} and "set-cookie" not in response.headers
        assert response.headers["referrer-policy"] == "same-origin"
        assert client.get("/internal/settings/status").status_code == 403
        assert client.get("/metrics").status_code == 403
        assert client.get("/admin", headers={"host": "a.work.example.org"}).status_code == 401
