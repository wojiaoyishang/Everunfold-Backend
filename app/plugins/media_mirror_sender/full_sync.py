"""Snapshot a selected receiver's full replay and account for its durable receipts."""

from uuid import UUID, uuid4

from sqlalchemy import Uuid, and_, func, insert, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from app.core.config import Settings
from app.core.jobs.service import now
from app.modules.media.models import MediaAsset

from app.modules.settings.media_mirror_status import (  # isort: skip
    FullSyncState as FullSyncState,
    FullSyncStatus as FullSyncStatus,
    _binding as _binding,
    _summaries as _summaries,
    full_sync_statuses as full_sync_statuses,
)
from app.modules.settings.media_mirror_targets import Destination, receivers

from .models import (
    MediaMirrorDelivery as Delivery,
)
from .models import (
    MediaMirrorFullSync as FullSync,
)
from .models import (
    MediaMirrorFullSyncItem as Item,
)
from .models import (
    MediaMirrorFullSyncRequest as Request,
)
from .outbox import SCAN_PAGE, delivery_values, enqueue


def _library_conditions() -> tuple[ColumnElement[bool], ...]:
    return (
        MediaAsset.storage_id == "local",
        MediaAsset.status == "ready",
        MediaAsset.deleted_at.is_(None),
        MediaAsset.removed_at.is_(None),
        MediaAsset.purged_at.is_(None),
        MediaAsset.purge_pending.is_(False),
    )


async def _active(session: AsyncSession, epoch: UUID, node: str) -> FullSync | None:
    return await session.scalar(
        select(FullSync)
        .where(
            FullSync.source_epoch == epoch,
            FullSync.node_id == node,
            FullSync.finished_at.is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def _cancel(session: AsyncSession, job: FullSync) -> None:
    await session.execute(
        update(Item)
        .where(Item.sync_id == job.id, Item.state == "pending")
        .values(state="skipped", error=None)
    )
    job.cancelled = True
    job.finished_at = now()
    await session.flush()


async def start_full_sync(
    session: AsyncSession, epoch: UUID, node: str, target: Destination, request_id: UUID
) -> tuple[FullSyncStatus, bool]:
    """Called under the site settings lock after validating the target and request."""
    request = await session.get(Request, (node, epoch, request_id))
    if request is not None:
        job = await session.get(FullSync, request.sync_id)
        assert job is not None
        return (await _summaries(session, [job]))[job.id], False
    job = await _active(session, epoch, node)
    binding = _binding(target)
    if job is not None:
        existing = (await _summaries(session, [job]))[job.id]
        if not existing.pending:
            job.finished_at = now()
            await session.flush()
            job = None
        elif job.binding_hash != binding:
            await _cancel(session, job)
            job = None
    created = job is None
    if job is None:
        job = FullSync(
            id=uuid4(), node_id=node, source_epoch=epoch, binding_hash=binding, started_at=now()
        )
        session.add(job)
        await session.flush()
        snapshot = select(literal(job.id, Uuid()), MediaAsset.object_key).where(
            *_library_conditions()
        )
        await session.execute(insert(Item).from_select(["sync_id", "object_key"], snapshot))
    session.add(Request(node_id=node, source_epoch=epoch, request_id=request_id, sync_id=job.id))
    summary = (await _summaries(session, [job]))[job.id]
    if created and not summary.total:
        job.finished_at = now()
        await session.flush()
        summary = (await _summaries(session, [job]))[job.id]
    return summary, created


async def prepare_full_sync_page(
    session: AsyncSession, config: Settings, epoch: UUID, node: str, target: Destination
) -> int:
    job = await _active(session, epoch, node)
    if job is None:
        return 0
    # The scheduler's destination snapshot can predate a concurrent pairing change.
    current = (await receivers(session, config, epoch, node)).get(node)
    if current is None or current.destination is None:
        return 0
    if job.binding_hash != _binding(current.destination):
        await _cancel(session, job)
        return 0
    if current.destination != target:
        return 0

    clock = now()
    pending = (Item.sync_id == job.id, Item.state == "pending")
    library_object = select(MediaAsset.object_key).where(
        MediaAsset.object_key == Item.object_key, *_library_conditions()
    )
    await session.execute(
        update(Item)
        .where(*pending, Item.queued_at.is_not(None), ~library_object.exists())
        .values(state="skipped", error=None)
    )
    delivery_key = (
        Delivery.node_id == node,
        Delivery.source_epoch == epoch,
        Delivery.object_key == Item.object_key,
    )
    expiry = (
        select(func.coalesce(Delivery.error, "delivery_interrupted"))
        .where(
            *delivery_key,
            Delivery.delivered_at.is_(None),
            Delivery.attempts >= config.outbox.max_attempts,
            Delivery.lease.is_(None),
        )
        .scalar_subquery()
    )
    await session.execute(
        update(Item)
        .where(*pending, Item.queued_at.is_not(None), expiry.is_not(None))
        .values(state="failed", error=expiry)
    )
    staged = await session.scalar(
        select(func.count()).select_from(Item).where(*pending, Item.queued_at.is_not(None))
    )
    slots = SCAN_PAGE - (staged or 0)
    if slots <= 0:
        return 0
    leased = select(Delivery.object_key).where(*delivery_key, Delivery.lease_until > clock)
    candidates = await session.execute(
        select(Item.object_key, MediaAsset)
        .outerjoin(
            MediaAsset, and_(MediaAsset.object_key == Item.object_key, *_library_conditions())
        )
        .where(*pending, Item.queued_at.is_(None), ~leased.exists())
        .order_by(Item.object_key)
        .limit(slots)
    )
    skipped: list[str] = []
    values = []
    for object_key, asset in candidates:
        if asset is None:
            skipped.append(object_key)
        else:
            values.append(delivery_values(node, epoch, asset, "put"))
    queued = await enqueue(session, values, full_sync=True)
    if skipped:
        await session.execute(
            update(Item).where(*pending, Item.object_key.in_(skipped)).values(state="skipped")
        )
    if queued:
        await session.execute(
            update(Item).where(*pending, Item.object_key.in_(queued)).values(queued_at=clock)
        )
    return len(queued)


async def pending_full_sync(
    session: AsyncSession, row: Delivery, target: Destination
) -> UUID | None:
    if row.visibility != "ready" or row.operation == "delete":
        return None
    return await session.scalar(
        select(Item.sync_id)
        .join(FullSync, FullSync.id == Item.sync_id)
        .where(
            FullSync.node_id == row.node_id,
            FullSync.source_epoch == row.source_epoch,
            FullSync.binding_hash == _binding(target),
            FullSync.finished_at.is_(None),
            Item.object_key == row.object_key,
            Item.state == "pending",
            Item.queued_at.is_not(None),
        )
    )


async def record_full_sync_delivery(
    session: AsyncSession, sync_id: UUID, row: Delivery, error: str | None, max_attempts: int
) -> None:
    state = "pending"
    if error is None:
        state = "confirmed"
    elif row.attempts >= max_attempts:
        state = "failed"
    await session.execute(
        update(Item)
        .where(
            Item.sync_id == sync_id,
            Item.object_key == row.object_key,
            Item.state == "pending",
            Item.queued_at.is_not(None),
        )
        .values(state=state, error=error)
    )


async def finish_full_syncs(session: AsyncSession, epoch: UUID, nodes: list[str]) -> None:
    waiting = select(Item.object_key).where(Item.sync_id == FullSync.id, Item.state == "pending")
    await session.execute(
        update(FullSync)
        .where(
            FullSync.source_epoch == epoch,
            FullSync.node_id.in_(nodes),
            FullSync.finished_at.is_(None),
            ~waiting.exists(),
        )
        .values(finished_at=now())
    )
