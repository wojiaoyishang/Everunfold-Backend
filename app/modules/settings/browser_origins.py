"""Resolve additional browser origins from site settings and enabled, bound nodes."""

from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.plugins.routes import plugin_route_policy
from app.core.runtime import Runtime
from app.modules.content.models import SiteSettings
from app.modules.settings.cors_settings import STORE_KEY
from app.modules.settings.models import FrontendNodeRegistry
from app.modules.settings.node_registry import registry_directory, registry_record


class ManagedBrowserOrigins:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        origin = (
            Headers(scope=scope).get("origin") if scope["type"] in {"http", "websocket"} else None
        )
        if origin and origin.startswith(("https://", "http://")):
            path = str(scope.get("path", ""))
            if not path.startswith(("/v1/", "/ws/", "/media/")):
                method = scope.get("method", "")
                if method == "OPTIONS":
                    method = Headers(scope=scope).get("access-control-request-method", method)
                if scope["type"] != "http" or plugin_route_policy(scope, method) is None:
                    return await self.app(scope, receive, send)
            runtime: Runtime | None = getattr(scope["app"].state, "runtime", None)
            if runtime:
                settings = runtime.settings
                if origin not in settings.cors.allowed_origins and await is_managed_origin(
                    runtime, origin
                ):
                    scope.setdefault("state", {})["managed_browser_origin"] = origin
        await self.app(scope, receive, send)


async def is_managed_origin(runtime: Runtime, origin: str) -> bool:
    try:
        async with runtime.database.session_factory() as session:
            if runtime.settings.cors.use_frontend_registry and origin in node_origins(
                await registry_record(session)
            ):
                return True
            origins = await session.scalar(
                select(SiteSettings.data[STORE_KEY]["allowed_origins"]).where(SiteSettings.id == 1)
            )
            return isinstance(origins, list) and origin in origins
    except (SQLAlchemyError, OSError, ValueError):
        return False


def node_origins(record: FrontendNodeRegistry | None) -> list[str]:
    if not record:
        return []
    return sorted(
        {
            canonical_origin(node.base_url)
            for node in registry_directory(record).targets.values()
            if node.enabled and node.base_url
        }
    )


def canonical_origin(url: str) -> str:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    host = f"[{host}]" if ":" in host else host
    default_port = 443 if parsed.scheme == "https" else 80
    if parsed.port is not None and parsed.port != default_port:
        host += f":{parsed.port}"
    return f"{parsed.scheme}://{host}"


def managed_origin(scope: Scope) -> str | None:
    value: object = scope.get("state", {}).get("managed_browser_origin")
    return value if isinstance(value, str) else None
