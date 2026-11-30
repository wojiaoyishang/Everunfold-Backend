"""Opt-in backend delivery of immutable media and visibility changes."""

from app.plugin_sdk import PluginRegistry, TaskDefinition, define_plugin

from .api import router
from .outbox import stage_media_change
from .schemas import PLUGIN_ID, RetryParameters


def setup(registry: PluginRegistry) -> None:
    registry.media_events.register(stage_media_change)
    registry.routes.register(
        router, prefix=f"/v1/plugins/{PLUGIN_ID}", access="permission", permission="settings:read"
    )
    registry.tasks.register(
        TaskDefinition(
            f"{PLUGIN_ID}.deliver",
            "媒体镜像投递",
            "app.plugins.media_mirror_sender.worker:deliver",
            interval=3,
            timeout=300,
            enabled=True,
            recover_interrupted=True,
            compact_noop=True,
        )
    )
    registry.tasks.register(
        TaskDefinition(
            f"{PLUGIN_ID}.retry",
            "重试媒体镜像投递",
            "app.plugins.media_mirror_sender.worker:retry",
            manual=True,
            manual_only=True,
            enabled=True,
            recover_interrupted=True,
            parameters=RetryParameters,
        )
    )


plugin = define_plugin(
    id=PLUGIN_ID,
    title="媒体镜像发送",
    description="向指定节点异步投递已登记媒体及其回收、恢复和清理状态。",
    version="1.1.0",
    author="Everunfold",
    preview="asset:assets/preview.webp",
    readme=(
        "在「设置 → 内容分发 → 媒体同步」启用节点接收，查看状态或立即同步。"
        "发送使用节点已有的内部配对。"
    ),
    setup=setup,
)
