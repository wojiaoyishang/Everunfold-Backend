"""Built-in, opt-in AI tools for the administration editor."""

from app.plugin_sdk import PluginRegistry, TaskDefinition, define_plugin

from .api import router
from .schemas import PLUGIN_ID, TASK_ID


def setup(registry: PluginRegistry) -> None:
    registry.routes.register(
        router, workspace_relay=True, prefix=f"/v1/plugins/{PLUGIN_ID}", access="session"
    )
    registry.tasks.register(
        TaskDefinition(
            TASK_ID,
            "AI 写作请求",
            "app.plugins.ai_writing.worker:deliver",
            interval=3,
            timeout=70,
            enabled=True,
        )
    )


plugin = define_plugin(setup=setup)
