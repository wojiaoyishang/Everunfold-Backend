"""API-only route assembly and request-owned transactions. No application in setup."""

from collections.abc import Callable, Coroutine
from copy import copy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.routing import APIRoute
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import HTTPConnection
from starlette.responses import Response
from starlette.routing import BaseRoute, Match, Mount, Route, WebSocketRoute
from starlette.types import Receive, Scope, Send

from app.core.plugins.route_auth import route_actor
from app.core.plugins.routes import RoutePolicy, copy_route
from app.core.plugins.state import enabled_ids, installed_info
from app.core.runtime import Runtime
from app.core.schemas import ErrorResponse
from app.modules.auth.permissions import Actor
from app.modules.auth.router import auth_runtime
from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings

if TYPE_CHECKING:
    from app.core.plugins.loader import LoadedPlugin, PluginCatalog
    from app.modules.settings.cache_schemas import CacheReceiverTarget


@dataclass(frozen=True)
class PluginRequestContext:
    plugin_id: str
    runtime: Runtime
    session: AsyncSession
    actor: Actor | None
    frontend_node_id: str | None = None

    async def verify_frontend(self, node_id: str) -> "CacheReceiverTarget":
        from app.core.plugins.frontend_identity import verify_frontend_node

        return await verify_frontend_node(self.runtime, self.session, node_id)


async def plugin_request(request: Request) -> PluginRequestContext:
    context = getattr(request.state, "plugin_context", None)
    if not isinstance(context, PluginRequestContext):
        raise RuntimeError("PluginRequest must be used inside a registered plugin route")
    return context


PluginRequest = Annotated[PluginRequestContext, Depends(plugin_request)]


def available(data: dict[str, Any], owner: str, catalog: "PluginCatalog") -> None:
    installed = {item.id: item for item in installed_info(data)}
    if owner not in enabled_ids(data):
        raise AuthFailure(404, 40489, "插件接口不可用")
    local = {item.info.id: item.info for item in catalog.plugins}
    pending, checked = [owner], set()
    while pending:
        identity = pending.pop()
        if identity in checked:
            continue
        checked.add(identity)
        current, applied = local.get(identity), installed.get(identity)
        if not current or not applied or current.build != applied.build:
            raise AuthFailure(503, 50389, "插件部署尚未同步")
        pending.extend(current.requires)


def guarded_route(
    base: type[APIRoute], owner: "LoadedPlugin", policy: RoutePolicy, catalog: "PluginCatalog"
) -> type[APIRoute]:
    class GuardedPluginRoute(base):  # type: ignore[valid-type,misc]
        def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
            original = super().get_route_handler()

            async def guarded(request: Request) -> Response:
                runtime = auth_runtime(request)
                async with runtime.database.session_factory() as session:
                    site = await session.get(SiteSettings, 1)
                    available(site.data if site else {}, owner.info.id, catalog)
                    frontend_node_id = None
                    actor = None
                    if policy.access == "frontend":
                        from app.core.plugins.frontend_identity import authenticated_frontend

                        frontend_node_id = await authenticated_frontend(runtime, session, request)
                    else:
                        actor = await route_actor(request, session, runtime, policy)
                    if policy.media_references:
                        from app.modules.media.locking import lock_references

                        await lock_references(session)
                    site = await session.scalar(
                        select(SiteSettings)
                        .where(SiteSettings.id == 1)
                        .with_for_update(read=not policy.media_references)
                        .execution_options(populate_existing=True)
                    )
                    available(site.data if site else {}, owner.info.id, catalog)
                    request.state.plugin_context = PluginRequestContext(
                        owner.info.id, runtime, session, actor, frontend_node_id
                    )
                    try:
                        response: Response = await original(request)
                        if response.status_code < 400:
                            await session.commit()
                        else:
                            await session.rollback()
                        return response
                    finally:
                        del request.state.plugin_context

            return guarded

    return GuardedPluginRoute


def managed_router(owner: "LoadedPlugin", catalog: "PluginCatalog") -> APIRouter:
    assembled = APIRouter()
    for contribution in owner.routes:
        for route in contribution.routes:
            copy_route(
                assembled,
                route.path,
                route,
                route_class=guarded_route(type(route), owner, contribution.policy, catalog),
                responses={
                    **route.responses,
                    **{
                        status: {"model": ErrorResponse}
                        for status in (401, 403, 404, 413, 422, 500, 503)
                    },
                },
            )
    return assembled


class DeferredPluginRouter:
    """Dispatch to native FastAPI routes only after checking the deployed plugin."""

    def __init__(
        self,
        application: FastAPI,
        catalog: "PluginCatalog",
        owner: "LoadedPlugin",
        *,
        managed: bool,
    ) -> None:
        self.application, self.catalog, self.owner = application, catalog, owner
        self.managed = managed
        self.router: APIRouter | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        connection = HTTPConnection(scope)
        runtime: Runtime | None = getattr(connection.app.state, "runtime", None)
        if runtime is None:
            raise AuthFailure(503, 50389, "插件部署尚未同步")
        async with runtime.database.session_factory() as session:
            data = await session.scalar(select(SiteSettings.data).where(SiteSettings.id == 1))
            available(data or {}, self.owner.info.id, self.catalog)
        lifecycle = getattr(connection.app.state, "plugin_lifecycle", None)
        if lifecycle:
            await lifecycle.ensure(self.owner)
        if self.router is None:
            plugin = self.owner.resolve()
            router = APIRouter(dependency_overrides_provider=self.application)
            router.include_router(
                managed_router(plugin, self.catalog) if self.managed else plugin.router
            )
            self.router = router
        await self.router(scope, receive, send)


class DeferredMount(Mount):
    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        # The real mount in the resolved router consumes the prefix exactly once.
        match, _ = super().matches(scope)
        return match, {}


def deferred_route(spec: dict[str, Any], target: DeferredPluginRouter) -> BaseRoute:
    path, name = spec["path"], spec.get("name")
    if spec.get("type") == "mount":
        return DeferredMount(path, app=target, name=name)
    if spec.get("type") == "websocket":
        return WebSocketRoute(path, target, name=name)
    methods = spec["methods"]
    route = Route(path, target, methods=methods, name=name, include_in_schema=False)
    # Starlette adds HEAD for GET; use exactly the methods advertised by the native route.
    route.methods = set(methods) if methods is not None else None
    return route


def mount_plugin_routes(application: FastAPI, catalog: "PluginCatalog") -> None:
    application.state.plugin_base_routes = tuple(application.routes)
    declarations: list[tuple[APIRoute | Route, RoutePolicy]] = []
    for owner in catalog.plugins:
        if owner.runtime_manifest is None:
            if owner.routes:
                application.include_router(managed_router(owner, catalog))
                declarations.extend(
                    (route, contribution.policy)
                    for contribution in owner.routes
                    for route in contribution.routes
                )
            continue
        target = DeferredPluginRouter(application, catalog, owner, managed=True)
        for spec in owner.runtime_manifest["routes"]:
            route = deferred_route(spec, target)
            assert isinstance(route, Route)
            application.router.routes.append(route)
            declarations.append(
                (
                    route,
                    RoutePolicy(
                        access=spec["access"],
                        permission=spec["permission"],
                        scope=spec["scope"],
                        media_references=spec.get("media_references", False),
                    ),
                )
            )
    application.state.plugin_http_routes = tuple(declarations)
    for owner in catalog.plugins:
        if owner.runtime_manifest is None:
            if owner.router.routes:
                application.include_router(owner.router)
            continue
        target = DeferredPluginRouter(application, catalog, owner, managed=False)
        for spec in owner.runtime_manifest["native_routes"]:
            application.router.routes.append(deferred_route(spec, target))

    indexed = [
        item
        for item in catalog.plugins
        if item.runtime_manifest
        and (item.runtime_manifest["routes"] or item.runtime_manifest["native_routes"])
    ]
    if indexed:

        def export_openapi() -> dict[str, Any]:
            # The host exposes no HTTP schema endpoint. Explicit offline introspection
            # needs the real FastAPI dependencies and response models for each route.
            version = application.router._get_routes_version()
            if application.openapi_schema and application._openapi_routes_version == version:
                return application.openapi_schema
            schema_app = copy(application)
            schema_app.router = copy(application.router)
            schema_app.router.routes = list(application.routes)
            schema_app.openapi_schema = None
            resolved = [item.resolve() for item in indexed]
            for plugin in resolved:
                if plugin.routes:
                    schema_app.include_router(managed_router(plugin, catalog))
            for plugin in resolved:
                if plugin.router.routes:
                    schema_app.include_router(plugin.router)
            application.openapi_schema = FastAPI.openapi(schema_app)
            application._openapi_routes_version = version
            return application.openapi_schema

        application.openapi = export_openapi  # type: ignore[method-assign]
