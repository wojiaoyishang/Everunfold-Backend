"""Node inventories require real socket IP AND the node's private deployment token."""

import hmac
import ipaddress
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access_diagnostics import SyncBoundary, log_access
from app.core.config import Settings, is_loopback_host
from app.core.responses import JSONResponseSuccess
from app.core.schemas import ErrorResponse, PublicResponse
from app.modules.auth.router import auth_runtime
from app.modules.auth.service import AuthFailure
from app.modules.media.locking import lock_references
from app.modules.settings.extension_usage import installed_plugins, scan_usage
from app.modules.settings.extensions_schemas import (
    ActivePluginContributions,
    ExtensionCatalog,
    ExtensionInventory,
    ExtensionUsage,
    ExtensionUsageQuery,
)
from app.modules.settings.extensions_service import catalog, install_inventory
from app.modules.settings.manual_sync import stage_node_recovery, stage_node_sync
from app.modules.settings.node_plugin_schemas import (
    BackendPluginChange,
    NodePluginChange,
    NodePresence,
    NodeWorkspace,
)
from app.modules.settings.node_plugins import change_plugin, node_presence, read_workspace
from app.modules.settings.node_registry import NodeBinding, NodeId, NodeRegistration, read_targets
from app.modules.settings.request_ip import read_ip_policy
from app.modules.settings.router import Authorized, cache_view
from app.modules.settings.schemas import (
    PolicyState,
    SaveNodeSiteOverrides,
    SavePolicy,
    SaveSettings,
)
from app.modules.settings.sync_access import SyncVisit, observe_sync, token_check

router = APIRouter(
    tags=["extensions"],
    responses={
        status: {"model": ErrorResponse} for status in (401, 403, 404, 409, 413, 415, 422, 500, 503)
    },
)


@router.get("/v1/admin/extensions/active-backend", response_model=PublicResponse[list[str]])
async def active_backend_plugins(ctx: Authorized) -> JSONResponseSuccess:
    from app.core.plugins.state import enabled_ids

    return JSONResponseSuccess(
        data=sorted(enabled_ids((await ctx.service.site()).data)),
        headers={"Cache-Control": "private, no-store"},
    )


@router.get(
    "/v1/admin/extensions/active-contributions",
    response_model=PublicResponse[ActivePluginContributions],
)
async def read_active_contributions(request: Request, ctx: Authorized) -> JSONResponseSuccess:
    from app.modules.settings.plugin_contributions import active_contributions

    lifecycle = request.app.state.plugin_lifecycle
    await lifecycle.refresh()
    return JSONResponseSuccess(
        data=await active_contributions(ctx.service, tuple(lifecycle.running.values())),
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/v1/admin/extensions", response_model=PublicResponse[ExtensionCatalog])
async def read_extensions(ctx: Authorized) -> JSONResponseSuccess:
    result = await catalog(ctx.service.session, ctx.service.config)
    if ctx.actor.auth_method != "session" or ctx.actor.role != "admin":
        for node in result.nodes:
            if node.policy:
                node.policy = node.policy.model_copy(update={"options": {}})
    return JSONResponseSuccess(data=result, headers={"Cache-Control": "private, no-store"})


@router.get("/v1/admin/frontend-nodes/presence", response_model=PublicResponse[list[NodePresence]])
async def presence(request: Request, ctx: Authorized) -> JSONResponseSuccess:
    include_ip = "connection-ip=1" in request.headers.get("accept", "")
    rows = await node_presence(ctx.service, request, include_ip=include_ip)
    return JSONResponseSuccess(
        data=rows if include_ip else [row.model_dump(exclude={"connection_ip"}) for row in rows],
        headers={"Cache-Control": "private, no-store"},
    )


@router.get(
    "/v1/admin/frontend-nodes/{node_id}/workspace", response_model=PublicResponse[NodeWorkspace]
)
async def frontend_workspace(node_id: NodeId, ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await read_workspace(ctx.service, node_id),
        headers={"Cache-Control": "private, no-store"},
    )


@router.patch(
    "/v1/admin/frontend-nodes/{node_id}/site-overrides", response_model=PublicResponse[PolicyState]
)
async def save_node_site_overrides(
    node_id: NodeId, payload: SaveNodeSiteOverrides, ctx: Authorized
) -> JSONResponseSuccess:
    await lock_references(ctx.service.session)
    site = await ctx.service.site(locked=True)
    current = await ctx.service.policy(node_id)
    if not current.delivery.enabled or site.source_epoch != payload.source_epoch:
        raise AuthFailure(409, 40920, "节点已停用或来源已更改")
    overrides = payload.overrides if payload.overrides.model_dump(exclude_none=True) else None
    if payload.theme_id is None:
        value = current.value.model_copy(update={"site_overrides": overrides})
    else:
        by_theme = dict(current.value.theme_overrides)
        if overrides is not None or current.value.site_overrides is not None:
            # An empty entry restores this theme's global defaults even on a legacy node.
            by_theme[payload.theme_id] = payload.overrides
        else:
            by_theme.pop(payload.theme_id, None)
        if len(by_theme) > 20:
            raise AuthFailure(422, 42232, "节点最多可以设置 20 个主题")
        value = current.value.model_copy(update={"theme_overrides": by_theme})
    await ctx.service.stage_policy(
        node_id,
        SavePolicy(expected_revision=payload.expected_revision, value=value),
        ctx.actor.id,
        site_overrides_change=True,
    )
    await ctx.service.session.commit()
    return cache_view(await ctx.service.policy(node_id))


@router.patch(
    "/v1/admin/frontend-nodes/{node_id}/plugins/{plugin_id}",
    response_model=PublicResponse[PolicyState],
)
async def save_node_plugin(
    node_id: NodeId, plugin_id: str, payload: NodePluginChange, ctx: Authorized
) -> JSONResponseSuccess:
    if ctx.actor.auth_method != "session" or ctx.actor.role != "admin":
        raise AuthFailure(403, 40364, "请使用站点管理员会话管理节点插件")
    return JSONResponseSuccess(
        data=await change_plugin(ctx.service, node_id, plugin_id, payload, ctx.actor.id)
    )


@router.patch(
    "/v1/admin/extensions/backend/{plugin_id}", response_model=PublicResponse[ExtensionCatalog]
)
async def save_backend_plugin(
    plugin_id: str, payload: BackendPluginChange, ctx: Authorized
) -> JSONResponseSuccess:
    if ctx.actor.auth_method != "session" or ctx.actor.role != "admin":
        raise AuthFailure(403, 40364, "请使用管理员会话管理后端插件")
    await lock_references(ctx.service.session)
    site = await ctx.service.site(locked=True)
    from app.core.plugins.state import installed_info

    installed = {p.id: p for p in installed_info(site.data)}
    if plugin_id not in installed:
        raise AuthFailure(409, 40925, "请先登记后端插件")
    state = await ctx.service.state(site)
    prefs = state.value.extensions
    explicit = prefs.enabled_plugins is not None
    selected = set((prefs.enabled_plugins if explicit else prefs.disabled_plugins) or [])
    ids = {plugin_id}
    if payload.enabled and payload.include_dependencies:
        pending = [plugin_id]
        while pending:
            for dep in installed[pending.pop()].requires:
                if dep not in installed:
                    raise AuthFailure(409, 40925, "后端插件缺少依赖")
                if dep not in ids:
                    ids.add(dep)
                    pending.append(dep)
    if payload.enabled == explicit:
        selected.update(ids)
    else:
        selected.difference_update(ids)
    if explicit:
        prefs.enabled_plugins = sorted(selected)
    else:
        prefs.disabled_plugins = sorted(selected)
    await ctx.service.save(
        SaveSettings(expected_revision=payload.expected_revision, value=state.value), ctx.actor.id
    )
    return JSONResponseSuccess(data=await catalog(ctx.service.session, ctx.service.config))


@router.post("/v1/admin/extensions/usage", response_model=PublicResponse[ExtensionUsage])
async def check_extension_usage(
    payload: ExtensionUsageQuery, ctx: Authorized
) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await scan_usage(
            ctx.service.session, await installed_plugins(ctx.service.session), payload.plugin_ids
        )
    )


async def authorize_node(
    node_id: str,
    request: Request,
    session: AsyncSession,
    config: Settings,
    visit: SyncVisit,
) -> NodeBinding:
    node = (await read_targets(session, config)).get(node_id)
    peers = (
        node.allowed_peer_ips
        if node is not None and node.allowed_peer_ips is not None
        else config.internal_auth.allowed_peer_ips
    )

    def denied(code: str) -> AuthFailure:
        visit.reason_code = code
        log_access(
            visit.operation,
            code,
            request=request,
            node_id=node_id,
            allowed_peer_ips=peers,
        )
        return AuthFailure(403, 40320, "内部请求未通过验证")

    try:
        address = ipaddress.ip_address(request.client.host if request.client else "")
        allowed = any(address in ipaddress.ip_network(network, strict=False) for network in peers)
    except ValueError:
        allowed = False
    supplied = request.headers.get("authorization", "")
    visit.token_check = token_check(supplied)
    if not allowed:
        raise denied("peer_not_allowed")
    if visit.token_check != "unchecked":
        raise denied("token_missing")
    if not node:
        raise denied("node_not_registered")
    if not node.enabled:
        raise denied("node_disabled")
    token = node.token(config, node_id, "inbound")
    if not token:
        raise denied("token_unconfigured")
    if not hmac.compare_digest(supplied.encode(), ("Bearer " + token).encode()):
        visit.token_check = "mismatch"
        raise denied("token_mismatch")
    visit.token_check = "matched"
    return node


@router.get("/internal/frontend-nodes/{node_id}/real-ip", include_in_schema=False)
async def read_node_ip_policy(node_id: NodeId, request: Request) -> JSONResponseSuccess:
    runtime = auth_runtime(request)
    visit = SyncVisit(
        operation="internal_request_ip_policy",
        node_id=node_id,
        peer_ip="",
        token_check="unchecked",
    )
    async with runtime.database.session_factory() as session:
        await authorize_node(node_id, request, session, runtime.settings, visit)
        policy = await read_ip_policy(session)
    return JSONResponseSuccess(data=policy, headers={"Cache-Control": "private, no-store"})


@router.post("/internal/frontend-nodes/{node_id}/sync", include_in_schema=False)
async def request_node_sync(node_id: NodeId, request: Request) -> JSONResponseSuccess:
    return await queue_node_sync(node_id, request, recovery=False)


@router.post("/internal/frontend-nodes/{node_id}/recover", include_in_schema=False)
async def request_node_recovery(node_id: NodeId, request: Request) -> JSONResponseSuccess:
    return await queue_node_sync(node_id, request, recovery=True)


async def queue_node_sync(node_id: str, request: Request, *, recovery: bool) -> JSONResponseSuccess:
    runtime = auth_runtime(request)
    config = runtime.settings
    operation: SyncBoundary = "internal_node_recovery" if recovery else "internal_node_sync"
    async with observe_sync(runtime, request, node_id, operation) as visit:
        async with runtime.database.session_factory() as session:
            await authorize_node(node_id, request, session, config, visit)
            await lock_references(session)
            # Node registration and pairing can change before we acquire the lock.
            target = await authorize_node(node_id, request, session, config, visit)
            if not target.settings_receiver_url:
                raise AuthFailure(409, 40925, "请先启用节点并绑定同步接收器")
            if recovery:
                queued = await stage_node_recovery(session, config, node_id)
            else:
                await stage_node_sync(session, config, node_id, actor="frontend_node")
                queued = True
            await session.commit()
        visit.reason_code = "sync_queued" if queued else "recovery_pending"
    return JSONResponseSuccess(data={"node_id": node_id, "queued": queued})


@router.post("/internal/extensions/{node_id}")
async def report_extensions(node_id: str, request: Request) -> JSONResponseSuccess:
    inventory_headers = {
        "Cache-Control": "private, no-store",
        "X-Everunfold-Plugin-Route-Counts": "1",
    }
    runtime = auth_runtime(request)
    config = runtime.settings
    async with observe_sync(runtime, request, node_id, "internal_extensions") as visit:
        async with runtime.database.session_factory() as session:
            node = await authorize_node(node_id, request, session, config, visit)
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > 512 * 1024:
                raise AuthFailure(413, 41320, "扩展清单过大")
        try:
            value = ExtensionInventory.model_validate_json(data)
            public_url = request.headers.get("x-everunfold-public-url")
            if public_url is not None:
                public_url = NodeRegistration(base_url=public_url, enabled=True).base_url
                parsed = urlsplit(public_url)
                if public_url and (
                    parsed.port == 0
                    or (parsed.scheme != "https" and not is_loopback_host(parsed.hostname or ""))
                ):
                    raise ValueError("invalid published origin")
        except ValueError as exc:
            raise AuthFailure(422, 42298, "扩展清单或前端发布 URL 无效") from exc
        async with runtime.database.session_factory() as session:
            await install_inventory(
                session, config, node_id, value, authorized_target=node, public_url=public_url
            )
            if (
                request.headers.get("x-everunfold-general-settings") == "1"
                and value.general_settings
            ):
                from app.modules.settings.general import paired_catalog
                from app.modules.settings.service import SettingsService

                # Recheck the pairing after commit before releasing template metadata.
                await authorize_node(node_id, request, session, config, visit)
                templates = await paired_catalog(SettingsService(session, config), node_id, None)
                visit.reason_code = "inventory_registered"
                return JSONResponseSuccess(
                    data={"node_id": node_id, "registered": True, "templates": templates.pages},
                    headers=inventory_headers,
                )
        visit.reason_code = "inventory_registered"
    return JSONResponseSuccess(
        data={"node_id": node_id, "registered": True}, headers=inventory_headers
    )
