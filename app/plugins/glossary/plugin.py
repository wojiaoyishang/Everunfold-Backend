from app.plugin_sdk import PluginRegistry, define_plugin

from .api import public, read_admin, write_admin


def setup(registry: PluginRegistry) -> None:
    prefix = "/v1/plugins/everunfold.glossary"
    registry.routes.register(public, workspace_relay=True, prefix=prefix, access="public")
    registry.routes.register(
        read_admin,
        workspace_relay=True,
        prefix=prefix,
        access="permission",
        permission="content:read",
    )
    registry.routes.register(
        write_admin,
        workspace_relay=True,
        prefix=prefix,
        access="permission",
        permission="content:write",
        media_references=True,
    )


plugin = define_plugin(setup=setup)
