from app.plugin_sdk import PluginRegistry, define_plugin

from .api import account, protected, public


def setup(registry: PluginRegistry) -> None:
    prefix = "/v1/plugins/example.routes"
    registry.routes.register(public, workspace_relay=True, prefix=prefix, access="public")
    registry.routes.register(account, workspace_relay=True, prefix=prefix)
    registry.routes.register(
        protected,
        workspace_relay=True,
        prefix=prefix,
        access="permission",
        permission="settings:read",
    )


plugin = define_plugin(setup=setup)
