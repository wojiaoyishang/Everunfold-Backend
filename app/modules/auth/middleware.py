"""No-store authentication responses, strict browser origins and bounded login bodies."""

from collections.abc import Iterable

from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.plugins.routes import plugin_route_policy, refresh_namespaced_route
from app.core.responses import JSONResponseFail, JSONResponseSuccess
from app.modules.maintenance.schemas import MAX_BUNDLE_BYTES
from app.modules.media.upload_schemas import MAX_ENCODED_ICON
from app.modules.settings.browser_origins import managed_origin


class JSONCORSMiddleware(CORSMiddleware):
    """Keep Starlette's access policy and headers, with the project's JSON body."""

    def preflight_response(self, request_headers: Headers) -> Response:
        result = super().preflight_response(request_headers)
        headers = {
            key: value
            for key, value in result.headers.items()
            if key not in {"content-type", "content-length"}
        }
        if result.status_code >= 400:
            return JSONResponseFail(
                status_code=result.status_code, msg="请求来源不被允许", headers=headers
            )
        return JSONResponseSuccess(status_code=result.status_code, headers=headers)


class BusinessCORSMiddleware:
    """Credentialed auth paths do not widen the existing public API's CORS behavior."""

    def __init__(self, app: ASGIApp, allowed_origins: list[str]) -> None:
        self.app = app
        self.plugins = JSONCORSMiddleware(
            app,
            allow_origins=allowed_origins,
            allow_credentials=True,
            allow_methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["*"],
            expose_headers=["Retry-After"],
        )
        self.private = JSONCORSMiddleware(
            app,
            allow_origins=allowed_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PATCH"],
            allow_headers=[
                "Accept",
                "Content-Type",
                "Authorization",
                "X-CSRF-Token",
                "X-Everunfold-Read-Receipt",
                "X-Everunfold-Read-Target",
                "X-Site-Locale",
                "X-Site-UI-Locale",
            ],
            expose_headers=["Retry-After", "X-Request-ID"],
        )
        self.public = JSONCORSMiddleware(
            app,
            allow_origins=allowed_origins,
            allow_credentials=False,
            allow_methods=["GET", "PUT"],
            allow_headers=[
                "Accept",
                "Content-Type",
                "Authorization",
                "X-Everunfold-Visitor",
                "X-Site-Locale",
                "X-Site-UI-Locale",
                "X-Everunfold-Read-Receipt",
                "X-Everunfold-Read-Target",
            ],
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        method = scope.get("method", "")
        if method == "OPTIONS":
            method = Headers(scope=scope).get("access-control-request-method", method)
        if scope["type"] == "http":
            await refresh_namespaced_route(scope, method)
        target = (
            self.plugins
            if scope["type"] == "http"
            and (
                str(scope.get("path", "")).startswith("/v1/plugins/")
                or plugin_route_policy(scope, method) is not None
            )
            else self.private
            if str(scope.get("path", "")).startswith(
                ("/v1/auth/", "/v1/admin/", "/v1/account/", "/v1/reader/")
            )
            else self.public
        )
        if origin := managed_origin(scope):
            # Use the standard preflight and response handling for this exact origin.
            target = JSONCORSMiddleware(
                self.app,
                allow_origins=[origin],
                allow_credentials=target.allow_credentials,
                allow_methods=target.allow_methods,
                allow_headers=["*"] if target.allow_all_headers else target.allow_headers,
                expose_headers=target.simple_headers.get("Access-Control-Expose-Headers", "").split(
                    ", "
                )
                if target is not self.public
                else [],
            )
        await target(scope, receive, send)


class AuthBoundaryMiddleware:
    def __init__(self, app: ASGIApp, allowed_origins: Iterable[str]) -> None:
        self.app = app
        self.allowed_origins = frozenset(allowed_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = str(scope.get("path", ""))
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        policy = plugin_route_policy(scope, scope["method"])
        is_plugin = policy is not None or path.startswith("/v1/plugins/")
        if not is_plugin and not path.startswith(
            ("/v1/auth/", "/v1/admin/", "/v1/account/", "/v1/reader/")
        ):
            await self.app(scope, receive, send)
            return

        async def private_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "private, no-store"
                headers["Pragma"] = "no-cache"
                headers.append("Vary", "Cookie, Origin, Authorization")
                headers["X-Content-Type-Options"] = "nosniff"
            await send(message)

        headers = Headers(scope=scope)
        origin = headers.get("origin")
        write = scope["method"] not in {"GET", "HEAD", "OPTIONS"}
        machine = path == "/v1/auth/api-keys/introspect" or (
            (
                is_plugin
                or path.startswith("/v1/admin/")
                or path
                in {
                    "/v1/reader/access",
                    "/v1/reader/access-page",
                    "/v1/reader/comments",
                    "/v1/reader/captcha/challenge",
                }
            )
            and headers.get("authorization", "").lower().startswith("bearer efk_")
        )
        if policy is not None and policy.access in {"public", "frontend"}:
            machine = True
        allowed = origin in self.allowed_origins or (
            origin is not None and origin == managed_origin(scope)
        )
        if (origin is not None or (write and not machine)) and not allowed:
            await JSONResponseFail(status_code=403, code=40310, msg="请求来源不被允许")(
                scope, receive, private_send
            )
            return
        if write and path in {"/v1/admin/media/upload", "/v1/account/avatars/upload"}:
            # The authenticated handler bounds the binary stream; do not prebuffer it here.
            await self.app(scope, receive, private_send)
            return
        if write:
            if (
                path == "/v1/auth/login"
                and headers.get("content-type", "").split(";", 1)[0].strip().lower()
                != "application/json"
            ):
                await JSONResponseFail(status_code=415, msg="请使用 JSON 请求")(
                    scope, receive, private_send
                )
                return
            messages: list[Message] = []
            length = 0
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                length += len(message.get("body", b""))
                if length > (
                    MAX_BUNDLE_BYTES + 1024
                    if path
                    in {
                        "/v1/admin/maintenance/import/preview",
                        "/v1/admin/maintenance/import/apply",
                    }
                    else 1100000
                    if path
                    in {
                        "/v1/admin/pages/save",
                        "/v1/admin/pages/templates",
                        "/v1/admin/content/create",
                        "/v1/admin/content/save",
                        "/v1/admin/content/publish",
                        "/v1/admin/content/schedule",
                        "/v1/admin/content/components/create",
                        "/v1/admin/content/components/save",
                        "/v1/admin/content/components/publish",
                        "/v1/admin/content/components/schedule",
                    }
                    else MAX_ENCODED_ICON + 2048
                    if path == "/v1/admin/icons/upload"
                    else 65536
                    if is_plugin or path.startswith("/v1/admin/")
                    else 16384
                ):
                    await JSONResponseFail(status_code=413, msg="请求内容过大")(
                        scope, receive, private_send
                    )
                    return
                messages.append(message)
                if not message.get("more_body", False):
                    break
            queued = iter(messages)

            async def replay() -> Message:
                return next(queued, {"type": "http.request", "body": b"", "more_body": False})

            await self.app(scope, replay, private_send)
        else:
            await self.app(scope, receive, private_send)
