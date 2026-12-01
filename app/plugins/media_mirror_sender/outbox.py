"""Stage the latest committed media state and reconcile previously registered assets."""

from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid5

from sqlalchemy import and_, case, func, not_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.jobs.service import now
from app.modules.content.models import SiteSettings
from app.modules.media.models import MediaAsset
from app.modules.settings.media_mirror_schemas import MediaMirrorNodeStatus
from app.modules.settings.media_mirror_targets import desired_nodes

from .models import (
    MediaMirrorDelivery,
    MediaMirrorFullSync,
    MediaMirrorFullSyncItem,
    MediaMirrorScan,
)

Operation = Literal["put", "visibility", "delete"]
SCAN_PAGE = 100
SCAN_INTERVAL = timedelta(minutes=10)


def delivery_event_id(node: str, epoch: UUID, key: str, revision: int) -> UUID:
    return uuid5(epoch, f"{node}\n{key}\n{revision}")


def delivery_values(
    node_id: str, epoch: UUID, asset: MediaAsset, operation: Operation
) -> dict[str, object]:
    return {
        "node_id": node_id,
        "source_epoch": epoch,
        "object_key": asset.object_key,
        "event_id": delivery_event_id(node_id, epoch, asset.object_key, asset.revision),
        "revision": asset.revision,
        "mime": asset.mime,
        "filename": asset.filename,
        "size": asset.size,
        "sha256": asset.sha256,
        "visibility": "ready" if asset.deleted_at is None else "hidden",
        "operation": operation,
        "attempts": 0,
        "next_attempt_at": now(),
        "delivered_at": None,
        "lease": None,
        "lease_until": None,
        "error": None,
    }


async def enqueue(
    session: AsyncSession, values: list[dict[str, object]], *, full_sync: bool = False
) -> set[str]:
    if not values:
        return set()
    row = MediaMirrorDelivery
    statement = insert(row).values(values)
    keys = ("node_id", "source_epoch", "object_key")
    predicate = row.revision < statement.excluded.revision
    if full_sync:
        predicate = and_(
            row.revision <= statement.excluded.revision,
            or_(row.lease_until.is_(None), row.lease_until <= now()),
        )
    update_row = statement.on_conflict_do_update(
        index_elements=keys,
        set_={key: statement.excluded[key] for key in values[0] if key not in keys},
        where=predicate,
    )
    if full_sync:
        return set(await session.scalars(update_row.returning(row.object_key)))
    await session.execute(update_row)
    return set()


async def stage_media_change(
    session: AsyncSession, media: MediaAsset, operation: Operation, settings: Settings
) -> None:
    # First delivery belongs to the upload step. Do not add new targets after its receipt.
    if operation == "put" or media.storage_id != "local" or media.status != "ready":
        return
    site = await session.get(SiteSettings, 1)
    if site is not None:
        targets = await desired_nodes(session, settings)
        if not targets:
            return
        needs_original = operation == "visibility" and media.deleted_at and not media.purge_pending
        delivered_nodes = set()
        if needs_original:
            delivered_nodes = set(
                await session.scalars(
                    select(MediaMirrorDelivery.node_id).where(
                        MediaMirrorDelivery.source_epoch == site.source_epoch,
                        MediaMirrorDelivery.object_key == media.object_key,
                        MediaMirrorDelivery.delivered_at.is_not(None),
                    )
                )
            )
        await enqueue(
            session,
            [
                delivery_values(
                    node,
                    site.source_epoch,
                    media,
                    "put" if needs_original and node not in delivered_nodes else operation,
                )
                for node in sorted(targets)
            ],
        )


def reconciliation_operation(asset: MediaAsset) -> Operation:
    if asset.purged_at is not None:
        return "delete"
    if asset.purge_pending:
        return "visibility"
    return "put"


async def backfill_page(session: AsyncSession, epoch: UUID, node: str, binding: str) -> int:
    current = now()
    await session.execute(
        insert(MediaMirrorScan)
        .values(node_id=node, source_epoch=epoch, receiver_url=binding, next_scan_at=current)
        .on_conflict_do_nothing()
    )
    scan = await session.get(MediaMirrorScan, (node, epoch), with_for_update=True)
    assert scan is not None
    if scan.receiver_url != binding:
        # A new receiver or storage location needs the already acknowledged objects as well.
        await reset_deliveries(session, epoch, [node], include_delivered=True, revoke_lease=True)
        scan.receiver_url, scan.after_id, scan.next_scan_at = binding, None, current
    if scan.next_scan_at > current:
        return 0
    query = (
        select(MediaAsset)
        .where(MediaAsset.storage_id == "local", MediaAsset.status == "ready")
        .order_by(MediaAsset.id)
        .limit(SCAN_PAGE)
    )
    if scan.after_id is not None:
        query = query.where(MediaAsset.id > scan.after_id)
    assets = list(await session.scalars(query))
    # Use the same key order as transactional media events to reduce lock contention.
    await enqueue(
        session,
        [
            delivery_values(node, epoch, asset, reconciliation_operation(asset))
            for asset in sorted(assets, key=lambda asset: asset.object_key)
        ],
    )
    if len(assets) == SCAN_PAGE:
        scan.after_id = assets[-1].id
    else:
        scan.after_id = None
        scan.next_scan_at = current + SCAN_INTERVAL
    return len(assets)


async def reset_deliveries(
    session: AsyncSession,
    epoch: UUID,
    nodes: list[str],
    *,
    include_delivered: bool,
    revoke_lease: bool = False,
) -> int:
    row = MediaMirrorDelivery
    current = now()
    query = update(row).where(row.source_epoch == epoch, row.node_id.in_(nodes))
    if not revoke_lease:
        query = query.where(or_(row.lease_until.is_(None), row.lease_until <= current))
        full, item = MediaMirrorFullSync, MediaMirrorFullSyncItem
        attached = (
            select(item.object_key)
            .join(full, full.id == item.sync_id)
            .where(
                full.node_id == row.node_id,
                full.source_epoch == row.source_epoch,
                full.finished_at.is_(None),
                item.object_key == row.object_key,
                item.state == "pending",
                item.queued_at.is_not(None),
            )
        )
        query = query.where(
            or_(row.visibility != "ready", row.operation == "delete", ~attached.exists())
        )
    if include_delivered:
        available_originals = select(MediaAsset.object_key).where(
            MediaAsset.status == "ready",
            MediaAsset.storage_id == "local",
            MediaAsset.purge_pending.is_(False),
            MediaAsset.purged_at.is_(None),
        )
        query = query.values(
            operation=case(
                (
                    and_(row.operation == "visibility", row.object_key.in_(available_originals)),
                    "put",
                ),
                else_=row.operation,
            )
        )
    else:
        query = query.where(row.delivered_at.is_(None), row.attempts > 0)
    requeued = (
        query.values(
            attempts=0,
            next_attempt_at=current,
            delivered_at=None,
            lease=None,
            lease_until=None,
            error=None,
        )
        .returning(row.node_id)
        .cte("requeued")
    )
    return await session.scalar(select(func.count()).select_from(requeued)) or 0


async def queue_status(
    session: AsyncSession, settings: Settings, epoch: UUID, nodes: list[str]
) -> dict[str, MediaMirrorNodeStatus]:
    if not nodes:
        return {}
    row = MediaMirrorDelivery
    exhausted = and_(row.attempts >= settings.outbox.max_attempts, row.lease.is_(None))
    summaries = await session.execute(
        select(
            row.node_id,
            row.error,
            func.count().filter(row.delivered_at.is_(None), not_(exhausted)),
            func.count().filter(row.delivered_at.is_(None), exhausted),
            func.max(row.delivered_at),
        )
        .where(row.source_epoch == epoch, row.node_id.in_(nodes))
        .group_by(row.node_id, row.error)
    )
    status: dict[str, MediaMirrorNodeStatus] = {
        node: {"pending": 0, "failed": 0, "last_success_at": None, "errors": {}} for node in nodes
    }
    for node, error, pending, failed, timestamp in summaries:
        status[node]["pending"] += pending
        status[node]["failed"] += failed
        if error:
            status[node]["errors"][error] = pending + failed
        if timestamp:
            status[node]["last_success_at"] = timestamp.isoformat()
    return status
