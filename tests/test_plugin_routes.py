"""Native HTTP route declarations and real PostgreSQL admission/transaction boundaries."""

import asyncio

import pytest
from fastapi import APIRouter, Depends, Request, WebSocket
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.config import Settings
from app.core.database import Database
from app.core.plugins.registry import PluginRegistry
from app.core.plugins.route_runtime import available
from app.core.plugins.routes import valid_path
from app.entrypoints.api import create_app
from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings
from app.modules.settings.models import SettingsAudit
from app.plugin_sdk import JSONResponseFail, JSONResponseSuccess, PluginRequest
from tests.plugin_fixtures import collect_plugins, define_plugin
from tests.test_accounts import ORIGIN, AccountsTest, headers
from tests.test_page_comments import comments as route_database  # noqa: F401


def test_routes_are_frozen_namespaced_and_keep_native_nested_dependencies() -> None:
    route = APIRouter()

    @route.api_route("/items/{identity:int}", methods=["GET", "PUT"], operation_id="item")
    async def item(identity: int) -> dict[str, int]:
        return {"identity": identity}

    parent = APIRouter()
    parent.include_router(route, prefix="/nested", dependencies=[Depends(lambda: None)])
    retained = []

    def setup(registry: PluginRegistry) -> None:
        retained.append(registry)
        registry.routes.register(parent, prefix="/api", access="public")

    plugin = define_plugin(id="test.routes", title="Routes", setup=setup)
    catalog = collect_plugins([(plugin, "0" * 64)])
    routes = catalog.plugins[0].routes[0].routes
    assert len(routes) == 2
    assert {x.path for x in routes} == {"/api/nested/items/{identity:int}"}
    assert {x.operation_id for x in routes} == {"test.routes.item.get", "test.routes.item.put"}
    assert all(len(x.dependencies) == 1 for x in routes)
    route.add_api_route("/late", lambda: {})
    parent.routes.clear()
    assert len(catalog.plugins[0].routes[0].routes) == 2
    with pytest.raises(RuntimeError, match="finished"):
        retained[0].routes.register(route)
    changed = collect_plugins(
        [(define_plugin(id="test.routes", title="Routes", setup=lambda r: None), "1" * 64)]
    )
    assert catalog.plugins[0].info.build != changed.plugins[0].info.build


def test_workspace_relay_policy_is_declared_on_active_routes() -> None:
    router = APIRouter()
    router.add_api_route("/local", lambda: {})
    router.add_api_route(
        "/workspace", lambda: {}, openapi_extra={"x-everunfold-workspace-relay": True}
    )
    router.add_api_route(
        "/more-local", lambda: {}, openapi_extra={"x-everunfold-workspace-relay": False}
    )
    registry = PluginRegistry("test.relay")
    registry.routes.register(router)
    assert [(p.routes[0].path, p.policy.workspace_relay) for p in registry.routes.items] == [
        ("/local", False),
        ("/workspace", True),
        ("/more-local", False),
    ]
    with pytest.raises(ValueError, match="relay"):
        PluginRegistry("test.frontend").routes.register(router, access="frontend")


@pytest.mark.parametrize("path", ["/../x", "/a/./b", "/a//b", "/%2e/x", "/a?b", "/x#y", "/x\\y"])
def test_routes_reject_noncanonical_paths(path: str) -> None:
    assert not valid_path(path)
    registry = PluginRegistry("test.routes")
    router = APIRouter()
    router.add_api_route("/ok", lambda: {})
    with pytest.raises(ValueError):
        registry.routes.register(router, prefix=path)


def test_routes_reject_ambiguous_operations_websockets_and_invalid_policies() -> None:
    router = APIRouter()
    router.add_api_route("/x/{id}", lambda id: {})
    registry = PluginRegistry("test.routes")
    registry.routes.register(router)
    conflict = APIRouter()
    conflict.add_api_route("/x/{name:int}", lambda name: {})
    with pytest.raises(ValueError, match="Duplicate plugin route"):
        registry.routes.register(conflict)
    with pytest.raises(ValueError, match="permission"):
        registry.routes.register(router, permission="settings:read")
    with pytest.raises(ValueError, match="permission"):
        registry.routes.register(router, access="permission", permission="made-up:admin")
    socket = APIRouter()
    socket.add_api_websocket_route("/socket", lambda: None)
    with pytest.raises(ValueError, match="native HTTP"):
        PluginRegistry("test.socket").routes.register(socket)
    operations = APIRouter()
    operations.add_api_route("/a", lambda: {}, operation_id="same")
    operations.add_api_route("/b", lambda: {}, operation_id="same")
    with pytest.raises(ValueError, match="operation ID"):
        PluginRegistry("test.operations").routes.register(operations)


def test_route_availability_requires_current_owner_and_dependency_builds() -> None:
    first = define_plugin(id="test.first", title="First", setup=lambda r: None)
    second = define_plugin(
        id="test.second", title="Second", setup=lambda r: None, requires=(first.id,)
    )
    catalog = collect_plugins([(first, "0" * 64), (second, "1" * 64)])
    data = {"_backend_plugins": catalog.snapshot()}
    available(data, second.id, catalog)
    data["_backend_plugins"][0]["info"]["build"] = "f" * 64
    with pytest.raises(AuthFailure) as mismatch:
        available(data, second.id, catalog)
    assert mismatch.value.status == 503
    data["extensions"] = {"disabled_plugins": [first.id]}
    with pytest.raises(AuthFailure) as disabled:
        available(data, second.id, catalog)
    assert disabled.value.status == 404


def test_native_router_preserves_fastapi_routes_and_host_precedence(
    monkeypatch: pytest.MonkeyPatch, test_settings: Settings
) -> None:
    def setup(registry: PluginRegistry) -> None:
        nested = APIRouter(prefix="/v1/example")

        @nested.get("/items/{item_id}")
        async def item(item_id: int) -> dict[str, int]:
            return {"id": item_id}

        @nested.websocket("/ws")
        async def socket(websocket: WebSocket) -> None:
            await websocket.accept()
            await websocket.send_text("ready")
            await websocket.close()

        @registry.router.get("/health/live")
        async def conflicting() -> dict[str, bool]:
            return {"plugin": True}

        registry.router.include_router(nested)
        managed = APIRouter()
        managed.add_api_route("/v1/auth/login", conflicting, methods=["POST"])
        registry.routes.register(managed, access="public")

    plugin = define_plugin(id="test.native", title="Native", setup=setup)
    catalog = collect_plugins([(plugin, "0" * 64)])
    monkeypatch.setattr("app.entrypoints.api.plugin_catalog", lambda: catalog)
    client = TestClient(create_app(test_settings))
    assert client.get("/v1/example/items/12").status_code == 404
    assert client.get("/health/live").json()["data"]["status"] == "alive"
    assert client.post("/v1/auth/login", json={}).status_code == 403
    assert "/v1/example/items/{item_id}" not in client.app.openapi()["paths"]

    from tools.export_plugin_routes import build_schema

    monkeypatch.setattr("tools.export_plugin_routes.plugin_catalog", lambda: catalog)
    assert "/v1/example/items/{item_id}" in build_schema("test.native")["paths"]


def test_plugin_native_http_admission_and_transaction_rollback(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx: AccountsTest = request.getfixturevalue("route_database")
    router = APIRouter()
    public = APIRouter()
    calls: list[str] = []

    async def dependency(request: Request) -> None:
        calls.append(request.url.path)

    @router.api_route(
        "/tx/{status:int}",
        methods=["POST", "PUT", "PATCH", "DELETE"],
        response_model=None,
        dependencies=[Depends(dependency)],
    )
    async def tx(status: int, ctx: PluginRequest) -> JSONResponseSuccess | JSONResponseFail:
        ctx.session.add(
            SettingsAudit(
                user_id=ctx.actor.id, resource="plugin-probe", revision=status, changes={}
            )
        )
        if status == 409:
            return JSONResponseFail(status_code=409)
        if status == 500:
            raise RuntimeError("rollback probe")
        return JSONResponseSuccess(data={"plugin": ctx.plugin_id, "status": status})

    @public.post("/callback")
    async def callback(request: Request, ctx: PluginRequest) -> JSONResponseSuccess:
        assert ctx.actor is None
        return JSONResponseSuccess(data={"body": (await request.body()).decode()})

    def setup(registry: PluginRegistry) -> None:
        registry.routes.register(router, prefix="/v1/test-http")
        registry.routes.register(public, prefix="/test-http", access="public")

    catalog = collect_plugins(
        [(define_plugin(id="test.http", title="HTTP", setup=setup), "0" * 64)]
    )
    monkeypatch.setattr("app.entrypoints.api.plugin_catalog", lambda: catalog)

    async def deployed() -> None:
        db = Database(ctx.settings.database.url.get_secret_value())
        try:
            async with db.session_factory() as session:
                site = await session.get(SiteSettings, 1)
                assert site is not None
                site.data = {
                    **site.data,
                    "_backend_plugins": catalog.snapshot(),
                    "extensions": {"enabled_plugins": ["test.http"]},
                }
                await session.commit()
        finally:
            await db.close()

    asyncio.run(deployed())
    with TestClient(
        create_app(ctx.settings), client=(ctx.peer, 50002), raise_server_exceptions=False
    ) as client:
        base = "/v1/test-http"
        callback_path = "/test-http/callback"
        callback_response = client.post(callback_path, content=b"raw signed payload")
        assert callback_response.status_code == 200, callback_response.text
        assert callback_response.json()["data"]["body"] == "raw signed payload"
        assert client.post(base + "/tx/200", headers={"Origin": ORIGIN}).status_code == 401
        assert calls == []  # Host admission precedes native/plugin dependencies.
        client.cookies.update(ctx.root.cookies)
        assert client.post(base + "/tx/200", headers={"Origin": ORIGIN}).status_code == 403
        assert calls == []
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            response = client.request(method, base + "/tx/200", headers=headers(ctx.root))
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "private, no-store"
        assert client.post(base + "/tx/409", headers=headers(ctx.root)).status_code == 409
        assert client.post(base + "/tx/500", headers=headers(ctx.root)).status_code == 500
        assert client.get(base + "/tx/200").status_code == 405
        assert client.post(callback_path, content=b"x" * 65537).status_code == 413
        assert client.post(callback_path, headers={"Origin": "http://evil.test"}).status_code == 403
        cors = client.options(
            base + "/tx/200",
            headers={
                "Origin": ORIGIN,
                "Access-Control-Request-Method": "DELETE",
                "Access-Control-Request-Headers": "X-CSRF-Token, X-Plugin-Custom",
            },
        )
        assert cors.status_code == 200
        assert cors.headers["access-control-allow-origin"] == ORIGIN
        assert cors.headers["access-control-allow-credentials"] == "true"

    async def rows() -> int:
        db = Database(ctx.settings.database.url.get_secret_value())
        try:
            async with db.session_factory() as session:
                return int(
                    await session.scalar(
                        select(func.count())
                        .select_from(SettingsAudit)
                        .where(SettingsAudit.resource == "plugin-probe")
                    )
                    or 0
                )
        finally:
            await db.close()

    assert asyncio.run(rows()) == 4


def test_plugin_openapi_is_exportable_without_a_runtime_and_has_standard_errors() -> None:
    from tools.export_plugin_routes import build_schema

    result = build_schema("example.routes")
    assert result["x-everunfold-plugin"] == "example.routes"
    assert all(path.startswith("/v1/plugins/example.routes/") for path in result["paths"])
    inspect = result["paths"]["/v1/plugins/example.routes/inspect"]
    assert inspect["get"]["operationId"] != inspect["post"]["operationId"]
    assert inspect["get"]["responses"]["401"]["content"]["application/json"]["schema"][
        "$ref"
    ].endswith("/ErrorResponse")
    assert "Greeting" in result["components"]["schemas"]
    with pytest.raises(ValueError):
        build_schema("missing.plugin")


def test_plugin_disable_serializes_with_an_active_request(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    ctx: AccountsTest = request.getfixturevalue("route_database")
    entered = threading.Event()
    router = APIRouter()

    @router.get("/hold")
    async def hold() -> JSONResponseSuccess:
        entered.set()
        await asyncio.sleep(0.4)
        return JSONResponseSuccess(data={"finished": True})

    catalog = collect_plugins(
        [
            (
                define_plugin(
                    id="test.hold",
                    title="Hold",
                    setup=lambda registry: registry.routes.register(router, access="public"),
                ),
                "0" * 64,
            )
        ]
    )
    monkeypatch.setattr("app.entrypoints.api.plugin_catalog", lambda: catalog)

    async def change(disable: bool) -> None:
        db = Database(ctx.settings.database.url.get_secret_value())
        try:
            async with db.session_factory() as session:
                site = await session.scalar(
                    select(SiteSettings).where(SiteSettings.id == 1).with_for_update()
                )
                site.data = {
                    **site.data,
                    "_backend_plugins": catalog.snapshot(),
                    "extensions": {"disabled_plugins": ["test.hold"] if disable else []},
                }
                await session.commit()
        finally:
            await db.close()

    asyncio.run(change(False))
    with TestClient(create_app(ctx.settings)) as client, ThreadPoolExecutor(2) as pool:
        running = pool.submit(client.get, "/hold")
        assert entered.wait(3)
        disabling = pool.submit(asyncio.run, change(True))
        time.sleep(0.08)
        assert not disabling.done()
        assert running.result(5).status_code == 200
        disabling.result(5)
        assert client.get("/hold").status_code == 404


def test_native_routes_and_lifecycle_follow_live_activation(
    request: pytest.FixtureRequest,
) -> None:
    from dataclasses import replace
    from typing import Any

    from fastapi import FastAPI
    from starlette.responses import PlainTextResponse
    from starlette.websockets import WebSocketDisconnect

    from app.core.plugins.definition import PluginRuntime
    from app.core.plugins.loader import LoadedPlugin, PluginCatalog

    ctx: AccountsTest = request.getfixturevalue("route_database")
    events: list[str] = []

    def setup(registry: PluginRegistry) -> None:
        @registry.router.get("/health/live")
        def conflict() -> dict[str, str]:
            return {"responded": "plugin"}

        @registry.router.get("/native/{id:int}")
        def native(id: int) -> dict[str, int]:
            return {"id": id}

        @registry.router.websocket("/native/events")
        async def socket(websocket: WebSocket) -> None:
            await websocket.accept()
            await websocket.send_text("ready")
            await websocket.close()

        nested = FastAPI()
        nested.add_api_route("/ping", lambda: PlainTextResponse("pong"))
        registry.router.mount("/nested", nested, name="nested")

    async def startup(context: PluginRuntime) -> None:
        events.append("start")

    async def shutdown(context: PluginRuntime) -> None:
        events.append("stop")

    plugin = define_plugin(
        id="test.indexed", title="Indexed", setup=setup, startup=startup, shutdown=shutdown
    )
    failed: list[str] = []

    async def fail_start(context: PluginRuntime) -> None:
        failed.append("start")
        raise RuntimeError("startup probe")

    broken = define_plugin(
        id="test.broken", title="Broken", setup=lambda r: None, startup=fail_start
    )
    dependent = define_plugin(
        id="test.dependent", title="Dependent", requires=(broken.id,), setup=lambda r: None
    )
    full = collect_plugins([(plugin, "3" * 64), (broken, "2" * 64), (dependent, "1" * 64)])
    actual = next(p for p in full.plugins if p.info.id == plugin.id)

    def resolve() -> LoadedPlugin:
        events.append("resolve")
        return actual

    catalog = PluginCatalog(
        tuple(
            replace(p, router=APIRouter(), resolver=resolve) if p is actual else p
            for p in full.plugins
        )
    )

    async def update(enabled: bool, *, mismatch: bool = False) -> None:
        db = Database(ctx.settings.database.url.get_secret_value())
        try:
            async with db.session_factory() as session:
                site = await session.get(SiteSettings, 1)
                assert site is not None
                snapshot: list[dict[str, Any]] = full.snapshot()
                if mismatch:
                    for entry in snapshot:
                        entry["info"]["build"] = "f" * 64
                site.data = {
                    **site.data,
                    "_backend_plugins": snapshot,
                    "extensions": {
                        "enabled_plugins": [p.info.id for p in full.plugins] if enabled else [],
                    },
                }
                await session.commit()
        finally:
            await db.close()

    asyncio.run(update(False))
    app = create_app(ctx.settings, plugins=catalog)
    with TestClient(app, client=(ctx.peer, 50002)) as client:
        assert client.get("/native/7").status_code == 404
        asyncio.run(update(True, mismatch=True))
        assert client.get("/native/7").status_code == 404
        assert events == []
        asyncio.run(update(True))
        assert client.portal is not None
        client.portal.call(app.state.plugin_lifecycle.refresh)
        assert "/native/{id}" in app.openapi()["paths"]
        assert client.get("/native/7").json() == {"id": 7}
        assert client.get("/nested/ping").text == "pong"
        with client.websocket_connect("/native/events") as socket:
            assert socket.receive_text() == "ready"
        assert events.count("start") == 1
        assert client.get("/health/live").json()["data"]["status"] == "alive"
        assert app.openapi()["paths"]["/health/live"]["get"]["tags"] == ["health"]
        assert failed and set(app.state.plugin_lifecycle.running) == {plugin.id}
        asyncio.run(update(False))
        assert client.get("/nested/ping").status_code == 404
        with pytest.raises(WebSocketDisconnect), client.websocket_connect("/native/events"):
            pytest.fail("disabled socket accepted")
        assert client.portal is not None
        client.portal.call(app.state.plugin_lifecycle.refresh)
        assert events[-1] == "stop"
        assert "/native/{id}" not in app.openapi()["paths"]
        asyncio.run(update(True))
        assert client.portal is not None
        client.portal.call(app.state.plugin_lifecycle.refresh)
        assert "/native/{id}" in app.openapi()["paths"]
        assert client.get("/native/9").json() == {"id": 9}
    assert events.count("start") == events.count("stop") == 2
