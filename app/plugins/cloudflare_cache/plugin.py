"""Purge by public URL, independently of the transport used by the origin."""

from app.plugin_sdk import PluginRegistry, define_plugin

from .api import router
from .purge import purge


def setup(registry: PluginRegistry) -> None:
    registry.routes.register(
        router,
        workspace_relay=True,
        prefix="/v1/plugins/core.cloudflare-cache",
        access="permission",
        permission="settings:write",
    )
    registry.publication.register("withdrawn", "优先清理旧缓存", purge)
    registry.publication.register("synced", "清理 Cloudflare 缓存", purge)


plugin = define_plugin(setup=setup)
