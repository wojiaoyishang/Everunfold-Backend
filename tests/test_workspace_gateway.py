import asyncio
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.core.runtime import Runtime
from app.core.workspace_address import (
    issued_workspace_host,
    validate_template,
    workspace_host,
    workspace_origin,
)
from app.modules.settings import workspace_gateway as gateway
from app.modules.settings.workspace_domain import domain_state
from app.modules.settings.workspace_domain_schemas import SaveWorkspaceDomain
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
    assert all(issued_workspace_host(o.removeprefix("https://")) for o in origins)
    assert not issued_workspace_host("api.work.example.org")
    assert not workspace_host(template, "a.old.work.example.org")
    assert any(x.startswith("https://web-b-") for x in origins)
    assert workspace_origin(template, "web-b", "https://a.example.org", "user") != workspace_origin(
        template, "web-b", "https://c.example.org", "user"
    )
    assert workspace_origin(template, "b", "https://admin.example.org", "one") != workspace_origin(
        template, "b", "https://admin.example.org", "two"
    )
    with pytest.raises(ValueError):
        validate_template("http://{node}.example.org")


def test_workspace_domain_modes_and_validation() -> None:
    deploy = "https://{node}.work.example.org"
    assert domain_state(None, deploy).effective_template == deploy
    assert domain_state({"mode": "disabled", "revision": 2}, deploy).effective_template is None
    change = SaveWorkspaceDomain(
        mode="custom", template=" HTTPS://{NODE}.new.example.org:443/ ", expected_revision=1
    )
    assert change.template == "https://{node}.new.example.org"
    for raw in (
        "https://example.org",
        "http://{node}.example.org",
        "https://{node}.a.org/path",
        "https://{node}.a.org:65536",
    ):
        with pytest.raises(ValueError):
            SaveWorkspaceDomain(mode="custom", template=raw, expected_revision=1)
    with pytest.raises(ValueError):
        SaveWorkspaceDomain(mode="deployment", template=deploy, expected_revision=0)
    with pytest.raises(ValueError):
        SaveWorkspaceDomain(mode="custom", expected_revision=0)


@pytest.mark.parametrize("deployment", [None, "https://{node}.work.example.org"])
def test_browser_handoff_and_scoped_business_api(
    monkeypatch: pytest.MonkeyPatch, deployment: str | None
) -> None:
    cache = Cache()
    runtime = SimpleNamespace(
        redis=cache,
        database=SimpleNamespace(session_factory=MagicMock()),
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
    app.add_middleware(
        gateway.WorkspaceGateway,
        template=deployment,
        primary_origin="https://api.work.example.org",
    )
    effective = AsyncMock(return_value=domain_state(None, "https://{node}.work.example.org"))
    monkeypatch.setattr(gateway, "read_workspace_domain", effective)
    monkeypatch.setattr(gateway, "current_target", AsyncMock(return_value=None))
    ticket = asyncio.run(store_grant(cast(Runtime, runtime), "ticket", grant))
    assert not any(b"primary-secret" in v for v in cache.entries.values())
    with TestClient(app, base_url=origin, follow_redirects=False) as client:
        path = "/v1/admin/frontend-nodes/b/site-overrides"
        form = {"ticket": ticket, "path": "/admin/settings?view=b"}
        assert client.get("/admin").status_code == 401
        # The real console remains reachable if its hostname shares the deployment suffix.
        assert client.get("/admin", headers={"host": "api.work.example.org"}).status_code == 404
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
        assert (
            client.patch(
                "/v1/admin/settings/workspace-domain", headers={"origin": origin}
            ).status_code
            == 403
        )
        effective.return_value = domain_state({"mode": "disabled", "revision": 1}, None)
        assert client.patch(path, headers={"origin": origin}).status_code == 401
        assert client.get("/admin", headers={"host": "a.work.example.org"}).status_code == (
            401 if deployment else 404
        )
