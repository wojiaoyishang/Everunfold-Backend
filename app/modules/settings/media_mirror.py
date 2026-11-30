"""Administrator controls for media delivery over existing node pairings."""

import asyncio

from sqlalchemy import select

from app.core.jobs.models import TaskPlan
from app.core.jobs.service import available, now
from app.core.plugins.loader import plugin_catalog
from app.core.plugins.state import enabled_ids, installed_info
from app.core.runtime import Runtime
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.settings.cache_schemas import CacheReceiverTarget
from app.modules.settings.media_mirror_schemas import (
    MIRROR_SENDER,
    MediaMirrorNode,
    MediaMirrorSenderSettings,
    MediaMirrorSettingsState,
    MediaMirrorSyncReceipt,
    SyncMediaMirror,
)
from app.modules.settings.media_mirror_targets import receivers
from app.modules.settings.models import SettingsAudit
from app.modules.settings.node_registry import read_targets
from app.modules.settings.service import SettingsService


def require_media_mirror_admin(actor: Actor) -> None:
    if actor.role != "admin" or actor.auth_method != "session":
        raise AuthFailure(403, 40364, "只有通过浏览器登录的站点管理员能管理媒体同步")


async def read_media_mirror(
    service: SettingsService, actor: Actor, runtime: Runtime
) -> MediaMirrorSettingsState:
    from app.modules.settings.cache_router import ReceiverFailure, receiver_request
    from app.plugins.media_mirror_sender.models import MediaMirrorScan
    from app.plugins.media_mirror_sender.outbox import queue_status

    require_media_mirror_admin(actor)
    site = await service.site()
    epoch = site.source_epoch
    states = await receivers(service.session, service.config, epoch)
    targets = await read_targets(service.session, service.config)
    statuses = await queue_status(service.session, service.config, epoch, list(states))
    scans = {
        s.node_id: s
        for s in await service.session.scalars(
            select(MediaMirrorScan).where(
                MediaMirrorScan.source_epoch == epoch, MediaMirrorScan.node_id.in_(states.keys())
            )
        )
    }
    installed = next((p for p in installed_info(site.data) if p.id == MIRROR_SENDER), None)
    task = await service.session.get(TaskPlan, MIRROR_SENDER + ".deliver")
    result = MediaMirrorSettingsState(
        revision=site.generation,
        source_epoch=epoch,
        sender_enabled=MIRROR_SENDER in enabled_ids(site.data),
        sender_available=bool(
            installed
            and any(
                p.info.id == MIRROR_SENDER and p.info.build == installed.build
                for p in plugin_catalog().plugins
            )
        ),
        delivery_enabled=bool(task and task.enabled),
        sender_settings=MediaMirrorSenderSettings(
            uploads_path=service.config.media.uploads_path,
            request_timeout_seconds=service.config.media_mirror.request_timeout_seconds,
            max_attempts=service.config.outbox.max_attempts,
            batch_size=service.config.outbox.batch_size,
        ),
        nodes=[
            MediaMirrorNode(
                node_id=node,
                receiver_enabled=r.enabled,
                policy_revision=r.revision,
                build=r.build,
                readiness=r.readiness,
                queue=statuses[node],
                receiver_settings=r.settings,
                paths_configurable=r.paths_configurable,
                scan_pending=bool(
                    r.destination
                    and (
                        node not in scans
                        or scans[node].next_scan_at <= now()
                        or scans[node].receiver_url != r.destination.scan_binding
                    )
                ),
            )
            for node, r in states.items()
        ],
    )
    await service.session.commit()
    limit = asyncio.Semaphore(6)

    async def probe(node: MediaMirrorNode) -> None:
        if node.readiness != "ready":
            return
        try:
            async with (
                asyncio.timeout(service.config.runtime.health_check_timeout_seconds + 1),
                limit,
            ):
                await receiver_request(
                    runtime,
                    targets.get(node.node_id),
                    CacheReceiverTarget(node_id=node.node_id, source_epoch=str(epoch)),
                    CacheReceiverTarget,
                    operation="media-status",
                )
                node.connection = "online"
        except ReceiverFailure as exc:
            node.connection = "unreachable" if exc.state == "unreachable" else "rejected"
        except TimeoutError:
            pass  # No probe slot within this refresh budget; do not report a network failure.

    await asyncio.gather(*(probe(n) for n in result.nodes))
    return result


async def sync_media_mirror(
    service: SettingsService, actor: Actor, node: str, change: SyncMediaMirror
) -> MediaMirrorSyncReceipt:
    from app.plugins.media_mirror_sender.models import MediaMirrorScan
    from app.plugins.media_mirror_sender.outbox import backfill_page, reset_deliveries

    require_media_mirror_admin(actor)
    site = await service.site(locked=True)
    task = await service.session.get(TaskPlan, MIRROR_SENDER + ".deliver")
    if MIRROR_SENDER not in await available(service.session) or not task or not task.enabled:
        raise AuthFailure(409, 40925, "媒体发送插件或投递任务未就绪")
    epoch = site.source_epoch
    r = (await receivers(service.session, service.config, epoch, node)).get(node)
    if epoch != change.source_epoch or not r or r.revision != change.expected_revision:
        raise AuthFailure(409, 40920, "节点或策略已更改，请刷新后重试")
    if not r.destination:
        raise AuthFailure(409, 40925, "节点媒体接收服务未就绪")
    scan = await service.session.get(MediaMirrorScan, (node, epoch), with_for_update=True)
    if scan:
        scan.next_scan_at = now()  # Resume an unfinished page; repeated clicks cannot rewind it.
    await backfill_page(service.session, epoch, node, r.destination.scan_binding)
    count = await reset_deliveries(service.session, epoch, [node], include_delivered=False)
    service.session.add(
        SettingsAudit(
            user_id=actor.id,
            resource="media-mirror.sync",
            revision=r.revision,
            changes={"node_id": node, "requeued": count},
        )
    )
    await service.session.commit()
    return MediaMirrorSyncReceipt(node_id=node, status="queued", requeued=count)
