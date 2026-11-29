"""Administrator-only delivery configuration for the media mirror sender."""

import os

from app.core.plugins.state import enabled_ids
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.settings.media_mirror_schemas import (
    MANAGED_TOKEN,
    MIRROR_SENDER,
    MIRROR_SETTINGS_KEY,
    MediaMirrorSettingsState,
    SaveMediaMirrorSettings,
    StoredMediaMirrorSettings,
    configured_media_mirror,
    valid_mirror_token,
)
from app.modules.settings.models import SettingsAudit
from app.modules.settings.node_registry import read_directory
from app.modules.settings.service import SettingsService


def require_media_mirror_admin(actor: Actor) -> None:
    if actor.role != "admin" or actor.auth_method != "session":
        raise AuthFailure(403, 40364, "只有通过浏览器登录的站点管理员能管理媒体镜像")


async def read_media_mirror(service: SettingsService, actor: Actor) -> MediaMirrorSettingsState:
    from app.plugins.media_mirror_sender.outbox import queue_status

    require_media_mirror_admin(actor)
    site = await service.site()
    if MIRROR_SENDER not in enabled_ids(site.data):
        raise AuthFailure(409, 40925, "请先启用媒体镜像发送插件")
    current = configured_media_mirror(site.data, service.config.media_mirror)
    directory = await read_directory(service.session, service.config)
    targets = current.settings.targets
    return MediaMirrorSettingsState(
        revision=current.revision,
        settings=current.settings,
        source="admin" if current.revision else "deployment",
        sender_enabled=MIRROR_SENDER in enabled_ids(site.data),
        available_nodes=sorted(directory.entries.keys() | targets.keys()),
        statuses=await queue_status(
            service.session, service.config, site.source_epoch, list(targets)
        ),
        token_configured={
            node: valid_mirror_token(os.environ.get(target.token_env, ""))
            for node, target in targets.items()
        },
    )


async def save_media_mirror(
    service: SettingsService, actor: Actor, change: SaveMediaMirrorSettings
) -> MediaMirrorSettingsState:
    require_media_mirror_admin(actor)
    site = await service.site(locked=True)
    if MIRROR_SENDER not in enabled_ids(site.data):
        raise AuthFailure(409, 40925, "请先启用媒体镜像发送插件")
    deployment = service.config.media_mirror
    current = configured_media_mirror(site.data, deployment)
    if current.revision != change.expected_revision:
        raise AuthFailure(409, 40920, "媒体镜像已更改，请重新读取后再保存")

    if current.settings != change.settings:
        directory = await read_directory(service.session, service.config)
        for node, target in change.settings.targets.items():
            if target == current.settings.targets.get(node) or target == deployment.targets.get(
                node
            ):
                continue
            if node not in directory.entries:
                raise AuthFailure(422, 42274, "请选择已登记的前端节点")
            if not MANAGED_TOKEN.fullmatch(target.token_env):
                raise AuthFailure(422, 42275, "令牌引用须为媒体镜像专用环境变量")

        saved = StoredMediaMirrorSettings(revision=current.revision + 1, settings=change.settings)
        site.data = {**site.data, MIRROR_SETTINGS_KEY: saved.model_dump(mode="json")}
        service.session.add(
            SettingsAudit(
                user_id=actor.id,
                resource="media-mirror",
                revision=saved.revision,
                changes={
                    "before": current.settings.model_dump(mode="json"),
                    "after": saved.settings.model_dump(mode="json"),
                },
            )
        )
    await service.session.commit()
    return await read_media_mirror(service, actor)
