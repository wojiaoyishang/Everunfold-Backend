"""Stream documents and Next assets through the paired internal receiver."""

import re
from urllib.parse import urlsplit

import httpx2 as httpx
from starlette.datastructures import Headers
from starlette.requests import HTTPConnection, Request
from starlette.types import Receive, Scope, Send

from app.core.runtime import Runtime
from app.modules.auth.service import AuthFailure
from app.modules.settings.node_registry import NodeBinding
from app.modules.settings.workspace_sessions import WorkspaceGrant

RENDER = "/internal/workspace/v1/render"
BROWSER_HEADERS = {
    "accept",
    "accept-language",
    "next-action",
    "content-type",
    "range",
    "rsc",
    "next-router-state-tree",
    "next-router-prefetch",
    "next-router-segment-prefetch",
    "next-url",
    "if-none-match",
    "if-modified-since",
    "if-range",
    "sec-fetch-dest",
}
RESPONSE_HEADERS = {
    "content-type",
    "x-action-revalidated",
    "x-action-redirect",
    "x-nextjs-rewritten-path",
    "x-nextjs-rewritten-query",
    "content-encoding",
    "content-length",
    "accept-ranges",
    "content-range",
    "content-disposition",
    "vary",
    "etag",
    "last-modified",
    "x-nextjs-postponed",
    "x-nextjs-stale-time",
    "content-security-policy",
}
PRIVATE = {
    "cache-control": "private, no-store",
    # Same-origin HTML form POSTs must retain their Origin for the gateway CSRF check.
    "referrer-policy": "same-origin",
    "x-content-type-options": "nosniff",
    "x-robots-tag": "noindex, nofollow",
}


def safe_path(path: str) -> bool:
    return (
        path.startswith("/")
        and "//" not in path
        and "\\" not in path
        and "%" not in path
        and not any(part in {".", ".."} for part in path.split("/"))
        and not any(ord(c) < 32 or ord(c) == 127 for c in path)
    )


def render_path(path: str) -> bool:
    root = path.split("/", 2)[1]
    return (
        safe_path(path)
        and root
        not in {
            "v1",
            "api",
            "media",
            "ws",
            "internal",
            "metrics",
            "logs",
            "health",
            "_nodes",
            "__workspace",
        }
        and not path.startswith("/admin/_nodes")
        and (not root.startswith("_") or root in {"_next", "__plugins"})
        and path != "/_next/image"
    )


async def forward_document(
    scope: Scope,
    receive: Receive,
    send: Send,
    target: NodeBinding,
    runtime: Runtime,
    grant: WorkspaceGrant,
) -> None:
    receiver = target.settings_receiver_url
    if not receiver:
        raise AuthFailure(409, 40925, "节点尚未登记内部接收地址")
    secret = target.token(runtime.settings, grant.node, "outbound")
    if len(secret) < 32:
        raise AuthFailure(503, 50320, "节点接收凭据不可用")
    path = scope["raw_path"].decode("ascii")
    if scope.get("query_string"):
        path += "?" + scope["query_string"].decode("ascii")
    headers = {k: v for k, v in Headers(scope=scope).items() if k in BROWSER_HEADERS}
    headers.update(
        {
            "authorization": "Bearer " + secret,
            "accept-encoding": "identity",
            "x-everunfold-workspace-path": path,
            "x-everunfold-workspace-origin": grant.origin,
            "x-everunfold-workspace-parent": grant.parent,
            "x-everunfold-node-id": grant.node,
            "x-everunfold-source-epoch": grant.epoch,
        }
    )
    connection = HTTPConnection(scope)
    for name in ("everunfold-admin-locale", "everunfold-admin-ui"):
        locale = connection.cookies.get(name, "")
        if re.fullmatch(r"[a-zA-Z0-9-]{1,32}", locale):
            headers["x-" + name] = locale
    body = None
    if scope["method"] not in {"GET", "HEAD"}:
        body = bytearray()
        async for chunk in Request(scope, receive).stream():
            body.extend(chunk)
            if len(body) > 8 * 1024 * 1024:
                raise AuthFailure(413, 41320, "节点表单超过大小限制")
    client = runtime.workspace_http
    if client is None:
        raise AuthFailure(503, 50320, "工作区未配置")
    # Build the wire request directly so pooled connections cannot replay response cookies.
    outgoing = httpx.Request(
        scope["method"],
        receiver + RENDER,
        headers=headers,
        content=bytes(body) if body is not None else None,
    )
    upstream = await client.send(outgoing, stream=True)
    try:
        if upstream.headers.get("x-everunfold-render-node") != grant.node:
            raise AuthFailure(502, 50227, "目标节点未提供工作区，请检查节点版本和内部接收地址")
        out = {k: v for k, v in upstream.headers.items() if k in RESPONSE_HEADERS}
        if location := upstream.headers.get("location"):
            parts = urlsplit(location)
            if (
                parts.netloc and f"{parts.scheme}://{parts.netloc}" != grant.origin
            ) or not safe_path(parts.path):
                raise AuthFailure(502, 50227, "目标节点返回了工作区之外的跳转")
            out["location"] = location
        out.update(PRIVATE)
        # Separate CSP policies are intersected, preserving the renderer's own directives.
        response_headers = list(Headers(out).raw)
        response_headers.append(
            (
                b"content-security-policy",
                f"frame-ancestors 'self' {grant.parent}; object-src 'none'".encode(),
            )
        )
        await send(
            {
                "type": "http.response.start",
                "status": upstream.status_code,
                "headers": response_headers,
            }
        )
        async for chunk in upstream.aiter_raw():
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        await send({"type": "http.response.body", "body": b""})
    finally:
        await upstream.aclose()
