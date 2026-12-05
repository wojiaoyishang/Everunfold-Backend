"""Relay an isolated workspace through the entry site's existing backend connection."""

import asyncio
import re
from urllib.parse import urlsplit

import httpx2 as httpx
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.plugins.frontend_identity import verify_frontend_node
from app.core.plugins.routes import (
    host_route_matches,
    plugin_route_policy,
    refresh_namespaced_route,
)
from app.core.responses import JSONResponseFail
from app.core.runtime import Runtime
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure, AuthService
from app.modules.content.models import SiteSettings
from app.modules.settings.node_registry import NodeBinding, read_targets
from app.modules.settings.workspace_render import PRIVATE, forward_document, render_path, safe_path
from app.modules.settings.workspace_sessions import (
    SESSION_SECONDS,
    WorkspaceGrant,
    binding_id,
    grant_key,
    load_grant,
    store_grant,
)

BOOT = "/__workspace/open"
KEEP = "/__workspace/renew"


RELAY = "/__workspace/request"
STATIC = (
    "/_next/static/",
    "/themes/",
    "/content-features/",
    "/plugin-assets/",
    "/__plugins/assets/",
    "/__plugins/admin/assets/",
)
ADMIN_FILES = "/__plugins/admin/files/"


def check_image(scope: Scope) -> None:
    image = HTTPConnection(scope).query_params.get("url", "")
    if not (image.startswith(STATIC) and safe_path(urlsplit(image).path)):
        raise AuthFailure(400, 40001, "图片路径无效")


def private_response(send: Send) -> Send:
    async def wrapped(message: Message) -> None:
        if message["type"] == "http.response.start":
            out = MutableHeaders(scope=message)
            for key in (
                "set-cookie",
                "access-control-allow-origin",
                "access-control-allow-credentials",
            ):
                if key in out:
                    del out[key]
            out.update(PRIVATE)
            out["content-security-policy"] = "sandbox; default-src 'none'; frame-ancestors 'none'"
        await send(message)

    return wrapped


async def current_target(
    runtime: Runtime, grant: WorkspaceGrant, *, probe: bool = False
) -> NodeBinding:
    async with runtime.database.session_factory() as db:
        user = await AuthService(db, runtime.settings.auth, runtime.password_limiter).require_user(
            grant.credential, None, write=False
        )
        if (
            str(user.id) != grant.user
            or user.must_change_password
            or not Actor.browser(user).has("settings:read")
        ):
            raise AuthFailure(403, 40364, "工作区授权已变更")
        target = (await read_targets(db, runtime.settings)).get(grant.node)
        site = await db.get(SiteSettings, 1)
        if (
            not target
            or not target.enabled
            or not target.settings_receiver_url
            or binding_id(target, runtime, grant.node) != grant.binding
            or not site
            or str(site.source_epoch) != grant.epoch
        ):
            raise AuthFailure(409, 40925, "节点配对已变更")
        if probe:
            await verify_frontend_node(runtime, db, grant.node)
        return target


class WorkspaceGateway:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        if not scope["path"].startswith("/__workspace/"):
            return await self.app(scope, receive, send)
        started = False

        async def track(message: Message) -> None:
            nonlocal started
            if message["type"] in {"http.response.start", "websocket.accept"}:
                started = True
            await send(message)

        try:
            await self.workspace(scope, receive, track, headers)
            return
        except AuthFailure as exc:
            status, code, message = exc.status, exc.code, exc.message
        except (RedisError, SQLAlchemyError, OSError, httpx.HTTPError, TimeoutError):
            status, code, message = 503, 50320, "工作区连接暂时不可用"
        if started:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1011})
            else:
                # A truncated stream must not be presented as a complete document.
                raise RuntimeError("workspace render stream interrupted")
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
        else:
            await JSONResponseFail(status_code=status, code=code, msg=message, headers=PRIVATE)(
                scope, receive, send
            )

    async def workspace(self, scope: Scope, receive: Receive, send: Send, headers: Headers) -> None:
        runtime: Runtime = scope["app"].state.runtime
        path, method = scope["path"], scope.get("method", "GET")
        ws = scope["type"] == "websocket"
        if headers.get("service-worker") == "script":
            raise AuthFailure(403, 40364, "工作区不支持注册服务工作线程")
        if path == BOOT and not ws and method == "POST":
            grant = await load_grant(runtime, "ticket", headers.get("x-workspace-ticket", ""))
            if not grant or grant.parent != headers.get("origin"):
                raise AuthFailure(403, 40310, "工作区凭证已失效")
            await current_target(runtime, grant)
            response: Response = JSONResponse(
                {
                    "session": await store_grant(runtime, "session", grant),
                    "assets": await store_grant(runtime, "assets", grant),
                },
                headers=PRIVATE,
            )
            return await response(scope, receive, send)
        if path.startswith("/__workspace/assets/") and not ws and method in {"GET", "HEAD"}:
            asset_id, _, tail = path.removeprefix("/__workspace/assets/").partition("/")
            logical = "/" + tail
            public_media = logical.startswith("/media/") or logical == "/v1/fonts.css"
            if not safe_path(logical) or not (
                logical.startswith((*STATIC, ADMIN_FILES))
                or logical == "/_next/image"
                or public_media
            ):
                raise AuthFailure(404, 40420, "工作区资源不存在")
            assets = await load_grant(runtime, "assets", asset_id)
            if not assets:
                raise AuthFailure(401, 40128, "工作区资源已过期")
            owner = await current_target(runtime, assets)
            prefix = ("/__workspace/assets/" + asset_id).encode()
            if not scope["raw_path"].startswith(prefix + b"/"):
                raise AuthFailure(400, 40001, "工作区地址无效")
            raw = scope["raw_path"][len(prefix) :]
            if logical.startswith(ADMIN_FILES):
                # Relative URLs in compiled admin CSS resolve inside its scoped asset tree.
                if not raw.startswith(ADMIN_FILES.encode()):
                    raise AuthFailure(400, 40001, "工作区地址无效")
                logical = "/plugin-assets/" + logical[len(ADMIN_FILES) :]
                raw = b"/plugin-assets/" + raw[len(ADMIN_FILES) :]
            if logical == "/_next/image":
                check_image(scope)
            if public_media:
                media_scope = {
                    **scope,
                    "path": "/_cdn/origin" + logical if logical.startswith("/media/") else logical,
                    "raw_path": b"/_cdn/origin" + raw if logical.startswith("/media/") else raw,
                    "headers": [
                        (k, v)
                        for k, v in scope["headers"]
                        if k.lower()
                        in {b"accept", b"range", b"if-none-match", b"if-modified-since"}
                    ],
                    "workspace_font_media_base": "../media",
                }
                return await self.app(media_scope, receive, private_response(send))
            return await forward_document(
                {**scope, "path": logical, "raw_path": raw},
                receive,
                send,
                owner,
                runtime,
                assets,
            )
        token = headers.get("x-workspace-session", "")
        grant = await load_grant(runtime, "session", token)
        if not grant or headers.get("origin") != grant.parent:
            raise AuthFailure(401, 40128, "工作区会话已过期")
        target = await current_target(runtime, grant, probe=(path == KEEP))
        if path == KEEP and method == "POST" and not ws:
            await runtime.redis.expire(grant_key(runtime, "session", token), SESSION_SECONDS)
            asset_id = headers.get("x-workspace-assets", "")
            if asset_id and await load_grant(runtime, "assets", asset_id) == grant:
                await runtime.redis.expire(grant_key(runtime, "assets", asset_id), SESSION_SECONDS)
            response = Response(status_code=204, headers=PRIVATE)
            return await response(scope, receive, send)
        if not path.startswith(RELAY + "/"):
            raise AuthFailure(404, 40420, "此地址不可用")
        path = path[len(RELAY) :]
        raw = scope.get("raw_path", b"")
        if not raw.startswith(RELAY.encode() + b"/"):
            raise AuthFailure(400, 40001, "工作区地址无效")
        scope = {**scope, "path": path, "raw_path": raw[len(RELAY) :]}
        if not safe_path(path):
            raise AuthFailure(404, 40420, "此地址不可用")
        if path == "/_next/image" and not ws and method in {"GET", "HEAD"}:
            check_image(scope)
            return await forward_document(scope, receive, send, target, runtime, grant)
        if not ws:
            await refresh_namespaced_route(scope, method)
        plugin = None if ws else plugin_route_policy(scope, method)
        if (
            plugin is None
            and not ws
            and method in {"GET", "HEAD", "POST", "PATCH", "PUT", "DELETE"}
            and render_path(path)
        ):
            return await forward_document(scope, receive, send, target, runtime, grant)
        api = path.startswith(
            (
                "/v1/admin/",
                "/v1/reader/",
                "/v1/public/",
                "/media/",
            )
        )
        if (
            method in {"GET", "HEAD"}
            and path.startswith("/v1/")
            and path.split("/")[2]
            in {
                "languages",
                "site",
                "contents",
                "comments",
                "taxonomies",
                "fonts.css",
            }
        ):
            api = True
        if method == "GET" and (
            path == "/v1/account/languages" or path.startswith("/v1/account/notifications")
        ):
            api = True
        if path == "/v1/auth/session" and method == "GET":
            api = True
        if plugin is not None:
            api = plugin.workspace_relay
        if path.startswith(
            (
                "/v1/admin/users",
                "/v1/admin/user-presets",
                "/v1/admin/access",
                "/v1/admin/api-key-applications",
                "/v1/admin/maintenance/",
            )
        ) and method not in {"GET", "HEAD"}:
            api = False
        if path == "/v1/admin/settings/cors" and method != "GET":
            api = False
        if path.startswith("/v1/admin/frontend-nodes/"):
            key = path.split("/")[4]
            api = (key in {"presence", "query-cache"} and method == "GET") or (
                key == grant.node and not path.endswith("/workspace-session")
            )
        if ws:
            api = bool(re.fullmatch(r"/ws/v1/collab/[0-9a-fA-F-]{36}", path))
        # Namespace alone grants no plugin access, including native plugin mounts under /v1.
        if api and plugin is None:
            api = host_route_matches(scope, method)
        if plugin is not None and not plugin.workspace_relay:
            api = False
        if not api:
            raise AuthFailure(403, 40364, "此操作需要使用站点后台")
        delegated = dict(scope)
        delegated["headers"] = [
            (k, v)
            for k, v in scope["headers"]
            if k.lower()
            not in {
                b"authorization",
                b"cookie",
                b"origin",
                b"host",
                b"forwarded",
                b"x-workspace-session",
                b"x-workspace-ticket",
                b"x-workspace-assets",
            }
            and not k.lower().startswith(b"x-forwarded-")
        ]
        h = MutableHeaders(scope=delegated)
        h["cookie"] = runtime.settings.auth.cookie_name + "=" + grant.credential
        h["host"] = urlsplit(runtime.settings.BACKEND_BASE_URL or grant.parent).netloc
        h["origin"] = grant.parent

        private_send = private_response(send)
        if ws:
            async with asyncio.timeout(SESSION_SECONDS):
                return await self.app(delegated, receive, private_send)
        await self.app(delegated, receive, private_send)
