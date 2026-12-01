"""Read historical media delivery progress regardless of sender activation."""

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, func, not_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.settings.media_mirror_schemas import MediaMirrorNodeStatus
from app.modules.settings.media_mirror_targets import Destination

from .media_mirror_models import MediaMirrorDelivery
from .media_mirror_models import (
    MediaMirrorFullSync as FullSync,
)
from .media_mirror_models import (
    MediaMirrorFullSyncItem as Item,
)

FullSyncState = Literal["queued", "running", "completed", "partial", "cancelled"]


@dataclass(frozen=True)
class FullSyncStatus:
    id: UUID
    status: FullSyncState
    total: int
    queued: int
    confirmed: int
    failed: int
    skipped: int
    pending: int
    errors: dict[str, int]
    started_at: datetime
    finished_at: datetime | None


def _binding(target: Destination) -> str:
    return hashlib.sha256(target.scan_binding.encode()).hexdigest()


async def _summaries(session: AsyncSession, jobs: list[FullSync]) -> dict[UUID, FullSyncStatus]:
    if not jobs:
        return {}
    rows = await session.execute(
        select(Item.sync_id, Item.state, Item.error, func.count(), func.count(Item.queued_at))
        .where(Item.sync_id.in_([job.id for job in jobs]))
        .group_by(Item.sync_id, Item.state, Item.error)
    )
    counts: dict[UUID, dict[str, int]] = {job.id: {} for job in jobs}
    queued: dict[UUID, int] = {job.id: 0 for job in jobs}
    errors: dict[UUID, dict[str, int]] = {job.id: {} for job in jobs}
    for sync_id, state, error, count, queued_count in rows:
        counts[sync_id][state] = counts[sync_id].get(state, 0) + count
        queued[sync_id] += queued_count
        if error is not None:
            errors[sync_id][error] = errors[sync_id].get(error, 0) + count
    summaries = {}
    for job in jobs:
        items = counts[job.id]
        state_name: FullSyncState
        if job.cancelled:
            state_name = "cancelled"
        elif job.finished_at is not None:
            state_name = "partial" if items.get("failed") else "completed"
        else:
            state_name = "running" if queued[job.id] else "queued"
        summaries[job.id] = FullSyncStatus(
            id=job.id,
            status=state_name,
            total=sum(items.values()),
            queued=queued[job.id],
            confirmed=items.get("confirmed", 0),
            failed=items.get("failed", 0),
            skipped=items.get("skipped", 0),
            pending=items.get("pending", 0),
            errors=errors[job.id],
            started_at=job.started_at,
            finished_at=job.finished_at,
        )
    return summaries


async def full_sync_statuses(
    session: AsyncSession,
    _config: Settings,
    epoch: UUID,
    nodes: list[str],
    *,
    target: Destination | None = None,
) -> dict[str, FullSyncStatus]:
    if not nodes:
        return {}
    query = select(FullSync).where(FullSync.source_epoch == epoch, FullSync.node_id.in_(nodes))
    if target is not None:
        query = query.where(FullSync.binding_hash == _binding(target))
    jobs = list(
        await session.scalars(
            query.ext(distinct_on(FullSync.node_id)).order_by(
                FullSync.node_id, FullSync.started_at.desc(), FullSync.id.desc()
            )
        )
    )
    summaries = await _summaries(session, jobs)
    return {job.node_id: summaries[job.id] for job in jobs}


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
