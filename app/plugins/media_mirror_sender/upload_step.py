"""Wait for one upload, rather than the mirror queue as a whole."""

from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.jobs.models import TaskPlan
from app.core.jobs.service import available
from app.modules.content.models import SiteSettings
from app.modules.media.models import MediaAsset
from app.modules.settings.media_mirror_targets import desired_nodes, receivers
from app.plugin_sdk import UploadStepResult, UploadStepStart

from .models import MediaMirrorDelivery, MediaMirrorScan
from .outbox import delivery_event_id, delivery_values, enqueue
from .schemas import PLUGIN_ID


async def start(
    session: AsyncSession, asset: MediaAsset, settings: Settings, *, reused: bool = False
) -> UploadStepStart | None:
    if asset.storage_id != "local":
        return None
    epoch = await session.scalar(select(SiteSettings.source_epoch).where(SiteSettings.id == 1))
    if epoch is None:
        return None
    nodes = sorted(await desired_nodes(session, settings))
    if not nodes:
        return None
    await enqueue(
        session,
        [delivery_values(node, epoch, asset, "put") for node in nodes],
        retry_upload_after=settings.outbox.max_attempts if reused else None,
    )
    step = UploadStepStart(
        payload={"epoch": str(epoch), "revision": asset.revision, "nodes": nodes},
        total=len(nodes),
        message="等待接收节点确认此文件",
    )

    if reused and (await check(session, asset, settings, step.payload)).state == "succeeded":
        return None
    return step


async def start_reused(
    session: AsyncSession, asset: MediaAsset, settings: Settings
) -> UploadStepStart | None:
    return await start(session, asset, settings, reused=True)


async def check(
    session: AsyncSession, asset: MediaAsset, settings: Settings, payload: dict[str, Any]
) -> UploadStepResult:
    epoch = UUID(payload["epoch"])
    revision: int = payload["revision"]
    nodes: list[str] = payload["nodes"]
    total = len(nodes)
    current_epoch = await session.scalar(
        select(SiteSettings.source_epoch).where(SiteSettings.id == 1)
    )
    if current_epoch != epoch or asset.revision != revision:
        return UploadStepResult(
            state="failed", completed=0, total=total, message="此文件的同步配置或版本已变更"
        )
    task = await session.get(TaskPlan, PLUGIN_ID + ".deliver")
    delivery_disabled = PLUGIN_ID not in await available(session) or (
        task is not None and not task.enabled
    )
    targets = await receivers(session, settings, epoch)
    rows = {
        row.node_id: row
        for row in await session.scalars(
            select(MediaMirrorDelivery).where(
                MediaMirrorDelivery.source_epoch == epoch,
                MediaMirrorDelivery.object_key == asset.object_key,
                MediaMirrorDelivery.node_id.in_(nodes),
            )
        )
    }
    scans = await session.execute(
        select(MediaMirrorScan.node_id, MediaMirrorScan.receiver_url).where(
            MediaMirrorScan.source_epoch == epoch, MediaMirrorScan.node_id.in_(nodes)
        )
    )
    bindings = {node: binding for node, binding in scans}

    confirmed = failed = 0
    for node in nodes:
        row, target = rows.get(node), targets.get(node)
        if (
            row is None
            or row.operation != "put"
            or row.visibility != "ready"
            or row.revision != revision
            or row.event_id != delivery_event_id(node, epoch, asset.object_key, revision)
            or row.sha256 != asset.sha256
            or target is None
            or not target.enabled
            or target.readiness in {"node_disabled", "unpaired"}
        ):
            failed += 1
            continue
        bound = bool(target.destination and bindings.get(node) == target.destination.scan_binding)
        exhausted = (
            row.delivered_at is None
            and row.lease is None
            and row.attempts >= settings.outbox.max_attempts
            and (target.destination is None or bound)
        )
        if row.delivered_at is not None and bound:
            confirmed += 1
        elif exhausted or delivery_disabled:
            failed += 1

    if confirmed == total:
        return UploadStepResult(
            state="succeeded", completed=confirmed, total=total, message="接收节点均已确认此文件"
        )
    if confirmed + failed == total:
        return UploadStepResult(
            state="failed",
            completed=confirmed,
            total=total,
            message=f"{failed} 个接收节点未能同步此文件",
        )
    return UploadStepResult(
        state="pending", completed=confirmed, total=total, message="等待接收节点确认此文件"
    )


async def cleanup(
    session: AsyncSession,
    asset: MediaAsset,
    settings: Settings,
    payload: dict[str, Any],
    rollback: bool,
) -> None:
    if not rollback or not payload:
        return  # Keep ordinary retries, or nothing was committed by start().
    epoch = UUID(payload["epoch"])
    nodes = set(payload["nodes"])
    nodes.update(
        await session.scalars(
            select(MediaMirrorDelivery.node_id).where(
                MediaMirrorDelivery.source_epoch == epoch,
                MediaMirrorDelivery.object_key == asset.object_key,
            )
        )
    )
    # The host increments the revision before this callback. Replacing a leased PUT with a newer
    # tombstone invalidates its worker acknowledgement and fences late writes on the receiver.
    await enqueue(
        session, [delivery_values(node, epoch, asset, "delete") for node in sorted(nodes)]
    )
