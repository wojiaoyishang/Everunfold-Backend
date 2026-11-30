"""Administrator controls for media delivery over existing node pairings."""

import asyncio
from collections.abc import Sequence
from pathlib import PurePosixPath, PureWindowsPath
from uuid import UUID

from pydantic import Field, field_validator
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
    MediaMirrorFullSyncProgress,
    MediaMirrorFullSyncReceipt,
    MediaMirrorNode,
    MediaMirrorProgressNode,
    MediaMirrorProgressState,
    MediaMirrorSenderSettings,
    MediaMirrorSettingsState,
    MediaMirrorSyncReceipt,
    StartMediaMirrorFullSync,
    SyncMediaMirror,
)
from app.modules.settings.media_mirror_targets import Destination, Receiver, receivers
from app.modules.settings.models import SettingsAudit
from app.modules.settings.node_registry import NodeBinding, read_targets
from app.modules.settings.service import SettingsService


class MediaMirrorReceiverPaths(CacheReceiverTarget):
    default_receive_directory: str | None = Field(default=None, max_length=3072)
    effective_receive_directory: str | None = Field(default=None, max_length=3072)

    @field_validator("default_receive_directory", "effective_receive_directory")
    @classmethod
    def absolute_path(cls, value: str | None) -> str | None:
        if value is not None and (
            any(ord(char) < 32 for char in value)
            or not (PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute())
        ):
            raise ValueError("The receiver storage path must be absolute")
        return value


def require_media_mirror_admin(actor: Actor) -> None:
    if actor.role != "admin" or actor.auth_method != "session":
        raise AuthFailure(403, 40364, "只有通过浏览器登录的站点管理员能管理媒体同步")


async def read_media_mirror(
    service: SettingsService, actor: Actor, runtime: Runtime
) -> MediaMirrorSettingsState:
    state, targets, _ = await _read_state(service, actor)
    await service.session.commit()
    await _probe_nodes(runtime, targets, state.source_epoch, state.nodes)
    return state


async def read_media_mirror_progress(
    service: SettingsService, actor: Actor, runtime: Runtime, node: str
) -> MediaMirrorProgressState:
    from app.plugins.media_mirror_sender.full_sync import full_sync_statuses

    base, targets, receivers_by_node = await _read_state(service, actor, only=node)
    statuses = await full_sync_statuses(
        service.session,
        service.config,
        base.source_epoch,
        [node],
        target=receivers_by_node[node].destination,
    )
    status = statuses.get(node)
    result = MediaMirrorProgressState(
        **base.model_dump(exclude={"nodes"}),
        nodes=[
            MediaMirrorProgressNode(
                **base.nodes[0].model_dump(),
                full_sync=(
                    MediaMirrorFullSyncProgress.model_validate(status, from_attributes=True)
                    if status
                    else None
                ),
                default_receive_directory=None,
                effective_receive_directory=None,
            )
        ],
    )
    await service.session.commit()
    await _probe_nodes(runtime, targets, result.source_epoch, result.nodes)
    return result


async def _read_state(
    service: SettingsService, actor: Actor, *, only: str | None = None
) -> tuple[MediaMirrorSettingsState, dict[str, NodeBinding], dict[str, Receiver]]:
    from app.plugins.media_mirror_sender.models import MediaMirrorScan
    from app.plugins.media_mirror_sender.outbox import queue_status

    require_media_mirror_admin(actor)
    site = await service.site()
    epoch = site.source_epoch
    states = await receivers(service.session, service.config, epoch, only)
    if only is not None and only not in states:
        raise AuthFailure(404, 40420, "节点不存在")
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
    return result, targets, states


async def _probe_nodes(
    runtime: Runtime, targets: dict[str, NodeBinding], epoch: UUID, nodes: Sequence[MediaMirrorNode]
) -> None:
    from app.modules.settings.cache_router import ReceiverFailure, receiver_request

    limit = asyncio.Semaphore(6)

    async def probe(node: MediaMirrorNode) -> None:
        if node.readiness != "ready":
            return
        try:
            async with (
                asyncio.timeout(runtime.settings.runtime.health_check_timeout_seconds + 1),
                limit,
            ):
                target = targets.get(node.node_id)
                identity = CacheReceiverTarget(node_id=node.node_id, source_epoch=str(epoch))
                if isinstance(node, MediaMirrorProgressNode):
                    paths = await receiver_request(
                        runtime, target, identity, MediaMirrorReceiverPaths, operation="media-paths"
                    )
                    node.default_receive_directory = paths.default_receive_directory
                    node.effective_receive_directory = paths.effective_receive_directory
                else:
                    await receiver_request(
                        runtime, target, identity, CacheReceiverTarget, operation="media-status"
                    )
                node.connection = "online"
        except ReceiverFailure as exc:
            node.connection = "unreachable" if exc.state == "unreachable" else "rejected"
        except TimeoutError:
            pass  # No probe slot within this refresh budget; do not report a network failure.

    await asyncio.gather(*(probe(node) for node in nodes))


async def _sync_target(
    service: SettingsService, actor: Actor, node: str, change: SyncMediaMirror
) -> tuple[UUID, int, Destination]:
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
    return epoch, r.revision, r.destination


async def sync_media_mirror(
    service: SettingsService, actor: Actor, node: str, change: SyncMediaMirror
) -> MediaMirrorSyncReceipt:
    from app.plugins.media_mirror_sender.models import MediaMirrorScan
    from app.plugins.media_mirror_sender.outbox import backfill_page, reset_deliveries

    epoch, revision, target = await _sync_target(service, actor, node, change)
    scan = await service.session.get(MediaMirrorScan, (node, epoch), with_for_update=True)
    if scan:
        scan.next_scan_at = now()  # Resume an unfinished page; repeated clicks cannot rewind it.
    await backfill_page(service.session, epoch, node, target.scan_binding)
    count = await reset_deliveries(service.session, epoch, [node], include_delivered=False)
    service.session.add(
        SettingsAudit(
            user_id=actor.id,
            resource="media-mirror.sync",
            revision=revision,
            changes={"node_id": node, "requeued": count},
        )
    )
    await service.session.commit()
    return MediaMirrorSyncReceipt(node_id=node, status="queued", requeued=count)


async def start_media_mirror_full_sync(
    service: SettingsService, actor: Actor, node: str, change: StartMediaMirrorFullSync
) -> MediaMirrorFullSyncReceipt:
    from app.plugins.media_mirror_sender.full_sync import start_full_sync

    epoch, revision, target = await _sync_target(service, actor, node, change)
    status, created = await start_full_sync(service.session, epoch, node, target, change.request_id)
    if created:
        service.session.add(
            SettingsAudit(
                user_id=actor.id,
                resource="media-mirror.full-sync",
                revision=revision,
                changes={"node_id": node, "job_id": str(status.id), "total": status.total},
            )
        )
    await service.session.commit()
    return MediaMirrorFullSyncReceipt(
        node_id=node,
        created=created,
        progress=MediaMirrorFullSyncProgress.model_validate(status, from_attributes=True),
    )
