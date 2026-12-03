from app.plugin_sdk import PluginRegistry, TaskDefinition, define_plugin

from .api import admin, hooks
from .config import PLUGIN_ID


def setup(registry: PluginRegistry) -> None:
    prefix = f"/v1/plugins/{PLUGIN_ID}"
    registry.routes.register(admin, workspace_relay=True, prefix=prefix, access="session")
    registry.routes.register(hooks, prefix=prefix, access="public", workspace_relay=False)
    registry.tasks.register(
        TaskDefinition(
            id=f"{PLUGIN_ID}.reconcile",
            title="Git 仓库文章同步",
            handler="app.plugins.git_blog_sync.worker:deliver",
            interval=10,
            timeout=600,
            enabled=True,
            compact_noop=True,
            recover_interrupted=True,
        )
    )


plugin = define_plugin(setup=setup)
