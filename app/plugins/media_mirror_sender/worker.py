"""Celery owns network delivery, while PostgreSQL owns retries and receipts."""

import asyncio
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx2 as httpx
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import Database
from app.core.jobs.models import TaskPlan
from app.core.jobs.service import available, now
from app.modules.content.models import SiteSettings
from app.modules.media.storage import LocalObjectStorage
from app.modules.settings.media_mirror_targets import Destination, receivers

from .full_sync import (
    finish_full_syncs,
    pending_full_sync,
    prepare_full_sync_page,
    record_full_sync_delivery,
)
from .models import MediaMirrorDelivery
from .outbox import backfill_page, queue_status, reset_deliveries
from .schemas import PLUGIN_ID, RetryParameters
from .transport import send

PARALLEL_DELIVERIES = 4


async def active_configuration(
    session: AsyncSession,
    config: Settings,
    node: str | None = None,
    *,
    require_delivery: bool = True,
) -> tuple[UUID, dict[str, Destination]] | None:
    if PLUGIN_ID not in await available(session):
        return None
    if require_delivery:
        plan = await session.get(TaskPlan, f"{PLUGIN_ID}.deliver")
        if plan is None or not plan.enabled:
            return None
    site = await session.get(SiteSettings, 1)
    if site is None:
        return None
    states = await receivers(session, config, site.source_epoch, node)
    return site.source_epoch, {n: r.destination for n, r in states.items() if r.destination}


async def still_authorized(
    session: AsyncSession, config: Settings, row: MediaMirrorDelivery, target: Destination
) -> bool:
    active = await active_configuration(session, config, row.node_id)
    return bool(active and active[0] == row.source_epoch and active[1].get(row.node_id) == target)


async def claim(
    database: Database, config: Settings, epoch: UUID, nodes: list[str], limit: int
) -> list[MediaMirrorDelivery]:
    row = MediaMirrorDelivery
    current = now()
    async with database.session() as session, session.begin():
        free = or_(row.lease_until.is_(None), row.lease_until <= current)
        await session.execute(
            update(row)
            .where(
                row.source_epoch == epoch,
                row.node_id.in_(nodes),
                row.delivered_at.is_(None),
                row.attempts >= config.outbox.max_attempts,
                row.lease_until <= current,
            )
            .values(lease=None, lease_until=None, error="delivery_interrupted")
        )
        rows = list(
            await session.scalars(
                select(row)
                .where(
                    row.source_epoch == epoch,
                    row.node_id.in_(nodes),
                    row.delivered_at.is_(None),
                    row.attempts < config.outbox.max_attempts,
                    row.next_attempt_at <= current,
                    free,
                )
                .order_by(row.next_attempt_at, row.node_id, row.object_key)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        until = current + timedelta(seconds=config.media_mirror.request_timeout_seconds + 20)
        for item in rows:
            item.lease = uuid4()
            item.lease_until = until
            item.attempts += 1
        return rows


async def complete(
    database: Database,
    config: Settings,
    row: MediaMirrorDelivery,
    target: Destination,
    error: str | None,
    *,
    full_sync_id: UUID | None = None,
    attempted: bool = True,
) -> bool:
    current = now()
    async with database.session() as session, session.begin():
        existing = await session.get(
            MediaMirrorDelivery,
            (row.node_id, row.source_epoch, row.object_key),
            with_for_update=True,
        )
        if (
            existing is None
            or row.lease is None
            or existing.lease != row.lease
            or existing.event_id != row.event_id
        ):
            # An overlapping transaction saved a newer visibility state, or reclaimed the lease.
            return False
        existing.lease = existing.lease_until = None
        if not attempted or not await still_authorized(session, config, row, target):
            existing.attempts -= 1
            return False
        existing.error = error
        if error is None:
            existing.delivered_at = current
        else:
            delay = min(2 ** min(existing.attempts, 16), config.outbox.retry_max_delay_seconds)
            existing.next_attempt_at = current + timedelta(seconds=delay)
        if full_sync_id is not None:
            await record_full_sync_delivery(
                session, full_sync_id, existing, error, config.outbox.max_attempts
            )
        return True


async def deliver(config: Settings) -> dict[str, Any]:
    database = Database(config.database.url.get_secret_value())
    try:
        async with database.session() as session:
            active = await active_configuration(session, config)
        if active is None:
            return {"processed": 0, "nodes": {}}
        epoch, targets = active
        if not targets:
            return {"processed": 0, "nodes": {}}
        scanned = full_sync_queued = 0
        for node, target in sorted(targets.items()):
            async with database.session() as session, session.begin():
                scanned += await backfill_page(session, epoch, node, target.scan_binding)
            async with database.session() as session, session.begin():
                full_sync_queued += await prepare_full_sync_page(
                    session, config, epoch, node, target
                )
        storage = LocalObjectStorage(config.uploads_directory)
        timeout = config.media_mirror.request_timeout_seconds
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=config.outbox.connect_timeout_seconds),
            limits=httpx.Limits(max_connections=PARALLEL_DELIVERIES),
            follow_redirects=False,
            trust_env=False,
        ) as client:

            async def run(row: MediaMirrorDelivery) -> bool:
                target = targets[row.node_id]
                async with database.session() as session:
                    job = await session.get(
                        MediaMirrorDelivery, (row.node_id, epoch, row.object_key)
                    )
                    if not job or job.lease != row.lease or job.event_id != row.event_id:
                        return False
                    authorized = await still_authorized(session, config, row, target)
                    full_sync_id = (
                        await pending_full_sync(session, row, target) if authorized else None
                    )
                if not authorized:
                    await complete(database, config, row, target, None, attempted=False)
                    return False
                error = await send(
                    client, row, target, storage, timeout, full_sync=full_sync_id is not None
                )
                return (
                    await complete(database, config, row, target, error, full_sync_id=full_sync_id)
                    and error is None
                )

            loop = asyncio.get_running_loop()
            deadline = loop.time() + 15
            remaining = config.outbox.batch_size
            processed = delivered = 0
            while remaining and loop.time() < deadline:
                jobs = await claim(
                    database, config, epoch, list(targets), min(PARALLEL_DELIVERIES, remaining)
                )
                if not jobs:
                    break
                successes = await asyncio.gather(*(run(row) for row in jobs))
                processed += len(jobs)
                delivered += sum(successes)
                remaining -= len(jobs)
        async with database.session() as session, session.begin():
            await finish_full_syncs(session, epoch, list(targets))
            return {
                "processed": processed,
                "delivered": delivered,
                "scanned": scanned,
                "full_sync_queued": full_sync_queued,
                "nodes": await queue_status(session, config, epoch, list(targets)),
            }
    finally:
        await database.close()


async def retry(config: Settings, parameters: RetryParameters) -> dict[str, int]:
    database = Database(config.database.url.get_secret_value())
    try:
        async with database.session() as session:
            active = await active_configuration(session, config, require_delivery=False)
        if active is None:
            return {"queued": 0}
        epoch, targets = active
        nodes = list(targets)
        if parameters.node_id:
            if parameters.node_id not in nodes:
                raise ValueError("unknown media mirror node")
            nodes = [parameters.node_id]
        if not nodes:
            return {"queued": 0}
        async with database.session() as session, session.begin():
            return {
                "queued": await reset_deliveries(
                    session, epoch, nodes, include_delivered=parameters.resend_delivered
                )
            }
    finally:
        await database.close()
