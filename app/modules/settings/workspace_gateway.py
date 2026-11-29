"""Route each dedicated workspace origin to its paired renderer and the shared API."""

import asyncio
import re
from urllib.parse import parse_qs, urlsplit

import httpx2 as httpx
from fastapi import Request
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import HTTPConnection
from starlette.responses import RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.plugins.routes import plugin_route_policy
from app.core.responses import JSONResponseFail
from app.core.runtime import Runtime
from app.core.workspace_address import issued_workspace_host, workspace_host, workspace_origin
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure, AuthService
from app.modules.content.models import SiteSettings
from app.modules.settings.node_registry import NodeBinding, read_targets
from app.modules.settings.service import SettingsService
from app.modules.settings.workspace_domain import read_workspace_domain
from app.modules.settings.workspace_render import PRIVATE, forward_document, render_path, safe_path
from app.modules.settings.workspace_sessions import (
    SESSION_SECONDS,
    WorkspaceGrant,
    grant_key,
    load_grant,
    store_grant,
)

BOOT = "/__workspace/open"
KEEP = "/__workspace/renew"


def workspace_cookie(origin: str) -> str:
    return (
        "__Host-everunfold-workspace"
        if origin.startswith("https://")
        else "everunfold-workspace-local"
    )


def set_workspace_cookie(response: Response, origin: str, value: str) -> None:
    secure = origin.startswith("https://")
    response.set_cookie(
        workspace_cookie(origin),
        value,
        max_age=SESSION_SECONDS,
        path="/",
        secure=secure,
        httponly=True,
        samesite="none" if secure else "lax",
    )
    if secure:
        # Supported browsers partition the session by the embedding site.
        response.headers["set-cookie"] += "; Partitioned"


async def exchange(scope: Scope, receive: Receive, runtime: Runtime, origin: str) -> Response:
    request = Request(scope, receive)
    if (
        request.method != "POST"
        or request.headers.get("content-type", "").split(";")[0]
        != "application/x-www-form-urlencoded"
    ):
        raise AuthFailure(405, 40501, "请从站点后台打开工作区")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 8192:
            raise AuthFailure(413, 41320, "请求过大")
    try:
        form = parse_qs(body.decode("ascii"), max_num_fields=2, strict_parsing=True)
        ticket, path = form["ticket"][0], form["path"][0]
        target = urlsplit(path)
        if (
            target.scheme
            or target.netloc
            or (path != KEEP and not re.fullmatch(r"/admin(?:/[^?#]*)?", target.path))
            or not safe_path(target.path)
            or target.path.startswith("/admin/_nodes")
            or "\\" in path
            or any(ord(c) < 32 or ord(c) == 127 for c in path)
        ):
            raise ValueError
    except (KeyError, UnicodeError, ValueError):
        raise AuthFailure(400, 40001, "工作区地址无效") from None
    grant = await load_grant(runtime, "ticket", ticket, origin)
    if not grant or grant.parent != request.headers.get("origin"):
        raise AuthFailure(403, 40310, "工作区凭证已失效")
    response = (
        Response(content="", media_type="text/html", headers=PRIVATE)
        if path == KEEP
        else RedirectResponse(path, 303, headers=PRIVATE)
    )
    set_workspace_cookie(response, origin, await store_grant(runtime, "session", grant))
    return response


async def current_target(runtime: Runtime, grant: WorkspaceGrant) -> NodeBinding:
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
            or not site
            or str(site.source_epoch) != grant.epoch
        ):
            raise AuthFailure(409, 40925, "节点配对已变更")
        return target


class WorkspaceGateway:
    def __init__(self, app: ASGIApp, template: str | None, primary_origin: str | None = None):
        self.app = app
        self.deployment_template = template
        self.primary_host = urlsplit(primary_origin or "").netloc.lower()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        host = headers.get("host", "").lower()
        if host == self.primary_host or (
            not issued_workspace_host(host)
            and not (self.deployment_template and workspace_host(self.deployment_template, host))
        ):
            return await self.app(scope, receive, send)
        started = False

        async def track(message: Message) -> None:
            nonlocal started
            if message["type"] in {"http.response.start", "websocket.accept"}:
                started = True
            await send(message)

        try:
            await self.workspace(scope, receive, track, headers, host)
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

    async def workspace(
        self, scope: Scope, receive: Receive, send: Send, headers: Headers, host: str
    ) -> None:
        runtime: Runtime = scope["app"].state.runtime
        path, method = scope["path"], scope.get("method", "GET")
        ws = scope["type"] == "websocket"
        cookies = HTTPConnection(scope).cookies
        if path != BOOT and not any(
            name in cookies
            for name in ("__Host-everunfold-workspace", "everunfold-workspace-local")
        ):
            raise AuthFailure(401, 40128, "请从站点后台打开工作区")
        async with runtime.database.session_factory() as db:
            domain = await read_workspace_domain(SettingsService(db, runtime.settings))
        template = domain.effective_template
        if not template or not workspace_host(template, host):
            raise AuthFailure(401, 40128, "工作区域名已变更，请从站点后台重新连接")
        origin = template.split(":", 1)[0] + "://" + host
        if path == BOOT and not ws:
            response = await exchange(scope, receive, runtime, origin)
            return await response(scope, receive, send)
        browser_origin = headers.get("origin")
        if (browser_origin and browser_origin != origin) or (
            (ws or method not in {"GET", "HEAD"}) and browser_origin != origin
        ):
            raise AuthFailure(403, 40310, "工作区请求来源无效")
        token = cookies.get(workspace_cookie(origin), "")
        grant = await load_grant(runtime, "session", token, origin)
        if not grant or workspace_origin(template, grant.node, grant.parent, grant.user) != origin:
            raise AuthFailure(401, 40128, "工作区会话已过期")
        target = await current_target(runtime, grant)
        if path == KEEP and method == "POST" and not ws:
            await runtime.redis.expire(grant_key(runtime, "session", token), SESSION_SECONDS)
            response = Response(status_code=204, headers=PRIVATE)
            set_workspace_cookie(response, origin, token)
            return await response(scope, receive, send)
        if not safe_path(path):
            raise AuthFailure(404, 40420, "此地址不可用")
        if headers.get("service-worker") == "script":
            raise AuthFailure(403, 40364, "工作区域名保留给当前后台会话")
        if path == "/_next/image" and not ws and method in {"GET", "HEAD"}:
            image = HTTPConnection(scope).query_params.get("url", "")
            if not (
                image.startswith(
                    (
                        "/themes/",
                        "/__plugins/assets/",
                        "/__plugins/admin/assets/",
                        "/content-features/",
                        "/_next/static/",
                    )
                )
                and safe_path(urlsplit(image).path)
            ):
                raise AuthFailure(400, 40001, "图片路径无效")
            return await forward_document(scope, receive, send, target, runtime, grant)
        if (
            not ws
            and method in {"GET", "HEAD", "POST", "PATCH", "PUT", "DELETE"}
            and render_path(path)
        ):
            return await forward_document(scope, receive, send, target, runtime, grant)
        api = path.startswith(
            (
                "/v1/admin/",
                "/v1/reader/",
                "/v1/reader-preview/",
                "/v1/public/",
                "/v1/plugins/",
                "/v1/extensions/artwork/",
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
                "reader-preview",
            }
        ):
            api = True
        if not ws:
            plugin = plugin_route_policy(scope, method)
            if plugin is not None:
                api = plugin.access in {"session", "permission", "public"}
        if path.startswith("/v1/account/notifications") and method == "GET":
            api = True
        if path == "/v1/auth/session" and method == "GET":
            api = True
        if path.startswith(
            (
                "/v1/admin/users",
                "/v1/admin/user-presets",
                "/v1/admin/access",
                "/v1/admin/api-key-applications",
                "/v1/admin/maintenance/",
                "/v1/admin/settings/workspace-domain",
            )
        ) and method not in {"GET", "HEAD"}:
            api = False
        if path.startswith("/v1/admin/frontend-nodes/"):
            key = path.split("/")[4]
            api = (key in {"presence", "query-cache"} and method == "GET") or (
                key == grant.node and not path.endswith("/workspace-session")
            )
        if ws:
            api = bool(re.fullmatch(r"/ws/v1/collab/[0-9a-fA-F-]{36}", path))
        if not api:
            raise AuthFailure(403, 40364, "此操作需要使用站点后台")
        delegated = dict(scope)
        delegated["headers"] = [
            (k, v)
            for k, v in scope["headers"]
            if k.lower() not in {b"authorization", b"cookie", b"origin", b"host", b"forwarded"}
            and not k.lower().startswith(b"x-forwarded-")
        ]
        h = MutableHeaders(scope=delegated)
        h["cookie"] = runtime.settings.auth.cookie_name + "=" + grant.credential
        h["host"] = urlsplit(runtime.settings.BACKEND_BASE_URL or grant.parent).netloc
        h["origin"] = grant.parent

        async def private_send(message: Message) -> None:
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
            await send(message)

        if ws:
            async with asyncio.timeout(SESSION_SECONDS):
                return await self.app(delegated, receive, private_send)
        await self.app(delegated, receive, private_send)
