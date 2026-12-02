"""API-only route assembly and request-owned transactions. No application in setup."""

from collections.abc import Callable, Coroutine, Iterable
from copy import copy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.routing import APIRoute, iter_route_contexts
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import URLPath
from starlette.responses import Response
from starlette.routing import BaseRoute, Match
from starlette.types import Receive, Scope, Send

from app.core.plugins.route_auth import route_actor
from app.core.plugins.routes import RoutePolicy, copy_route
from app.core.plugins.state import plugin_availability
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
    state = plugin_availability(data, catalog)
    if owner not in state.enabled:
        raise AuthFailure(404, 40489, "插件接口不可用")
    if owner not in state.ready:
        raise AuthFailure(503, 50389, "插件部署尚未同步")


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


@dataclass(frozen=True)
class ActiveRouteTable:
    router: APIRouter
    owners: tuple[tuple[BaseRoute, str, bool], ...]
    policies: tuple[tuple[APIRoute, RoutePolicy], ...]


@dataclass(frozen=True)
class PreparedRoutes:
    managed: BaseRoute | None
    native: BaseRoute | None
    policies: tuple[tuple[APIRoute, RoutePolicy], ...]


class LivePluginRoutes(BaseRoute):
    """Pin matching, middleware policy and dispatch to one active route table per request."""

    def __init__(self, app: FastAPI, catalog: "PluginCatalog") -> None:
        self.app, self.catalog = app, catalog
        self.table = ActiveRouteTable(APIRouter(), (), ())
        self.prepared: dict[str, PreparedRoutes] = {}

    def prepare(self, plugin: "LoadedPlugin") -> PreparedRoutes:
        identity = plugin.info.id
        if identity in self.prepared:
            return self.prepared[identity]
        router = APIRouter(dependency_overrides_provider=self.app)
        managed = native = None
        if plugin.routes:
            router.include_router(managed_router(plugin, self.catalog))
            managed = router.routes[-1]
        if plugin.router.routes:
            router.include_router(plugin.router)
            native = router.routes[-1]
        # FastAPI includes are lazy. Resolve nested route contexts before publishing.
        tuple(iter_route_contexts(router.routes))
        result = PreparedRoutes(
            managed,
            native,
            tuple((route, group.policy) for group in plugin.routes for route in group.routes),
        )
        self.prepared[identity] = result
        return result

    def publish(self, plugins: Iterable["LoadedPlugin"]) -> None:
        active = {plugin.info.id: self.prepare(plugin) for plugin in plugins}
        owners = [
            (routes.managed, identity, True)
            for identity, routes in active.items()
            if routes.managed is not None
        ]
        owners.extend(
            (routes.native, identity, False)
            for identity, routes in active.items()
            if routes.native is not None
        )
        router = APIRouter(routes=[route for route, _, _ in owners])
        policies = tuple(policy for entry in active.values() for policy in entry.policies)
        self.table = ActiveRouteTable(router, tuple(owners), policies)
        self.prepared = active
        self.app.openapi_schema = None

    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        table = scope.setdefault("everunfold.plugin_routes", self.table)
        partial = None
        for route, owner, managed in table.owners:
            match, child = route.matches(scope)
            if match is Match.NONE:
                continue
            child = {**child, "everunfold.plugin_route": (route, owner, managed)}
            if match is Match.FULL:
                return match, child
            if partial is None:
                partial = child
        if partial is not None:
            return Match.PARTIAL, partial
        if scope.get("everunfold.plugin_unavailable"):
            return Match.FULL, {}
        return Match.NONE, {}

    def url_path_for(self, name: str, /, **path_params: Any) -> URLPath:
        return self.table.router.url_path_for(name, **path_params)

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        if "everunfold.plugin_route" not in scope:
            raise AuthFailure(503, 50389, "插件部署尚未同步")
        route, owner, managed = scope["everunfold.plugin_route"]
        if not managed:
            # A native endpoint, WebSocket or mount can outlive the last refresh.
            runtime = self.app.state.runtime
            async with runtime.database.session_factory() as session:
                data = await session.scalar(select(SiteSettings.data).where(SiteSettings.id == 1))
                try:
                    available(data or {}, owner, self.catalog)
                except AuthFailure:
                    if scope["type"] == "websocket":
                        await send({"type": "websocket.close", "code": 1008})
                        return
                    raise
        await route.handle(scope, receive, send)


def mount_plugin_routes(application: FastAPI, catalog: "PluginCatalog") -> LivePluginRoutes:
    live = LivePluginRoutes(application, catalog)
    application.state.plugin_base_routes = tuple(application.routes)
    application.state.plugin_routes = live
    application.router.routes.append(live)

    def openapi() -> dict[str, Any]:
        if application.openapi_schema is None:
            schema_app = copy(application)
            schema_app.router = copy(application.router)
            schema_app.router.routes = [
                # OpenAPI keeps the last operation for a path/method; dispatch uses the first.
                *reversed(live.table.router.routes),
                *application.state.plugin_base_routes,
            ]
            application.openapi_schema = FastAPI.openapi(schema_app)
        return application.openapi_schema

    application.openapi = openapi  # type: ignore[method-assign]
    return live
