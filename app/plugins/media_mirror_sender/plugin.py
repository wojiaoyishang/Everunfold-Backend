"""Opt-in backend delivery of immutable media and visibility changes."""

from app.plugin_sdk import (
    GeneralComponent,
    GeneralMeta,
    GeneralSettings,
    MediaUploadStep,
    PluginRegistry,
    TaskDefinition,
    define_plugin,
)

from .api import router
from .outbox import stage_media_change
from .schemas import PLUGIN_ID, RetryParameters
from .upload_step import check, cleanup, start, start_reused


def describe_settings(settings: GeneralSettings) -> None:
    page = settings.page(GeneralMeta(page_id="core.settings.media-mirror"))
    if page:
        page.components.add(
            GeneralComponent(
                id=f"{PLUGIN_ID}.sender",
                section="core.settings.media-mirror.main",
                kind="status",
                control="host.media-mirror.sender",
                label="后端发送",
                order=10,
            )
        )


def setup(registry: PluginRegistry) -> None:
    registry.general_settings.extend(describe_settings)
    registry.media_events.register(stage_media_change)
    registry.media_uploads.register(
        MediaUploadStep(
            id="mirror",
            label="同步媒体资源",
            start=start,
            start_reused=start_reused,
            check=check,
            cleanup=cleanup,
            failure_policy=lambda settings: settings.media_mirror.upload_failure_policy,
            timeout_seconds=600,
            order=100,
        )
    )
    registry.routes.register(
        router,
        workspace_relay=True,
        prefix=f"/v1/plugins/{PLUGIN_ID}",
        access="permission",
        permission="settings:read",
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


plugin = define_plugin(setup=setup)
