"""Commit cache changes with the public version and dispatch them from the Worker."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import Database
from app.core.plugins.loader import plugin_catalog
from app.core.plugins.publication import PublicationContext, PublicationFailure, PublicationStep
from app.core.plugins.state import (
    CATALOG_KEY,
    cache_event_subscribers,
    enabled_ids,
    plugin_availability,
)
from app.modules.content.models import SiteSettings
from app.modules.settings.cache_event_schema import (
    CacheChange,
    CacheEvent,
    CacheEventHandler,
    CacheResource,
)
from app.modules.settings.models import CacheEventDelivery, CacheEventRecord, SettingsDeliveryEvent
from app.modules.settings.node_registry import read_directory


async def synced(session: AsyncSession, config: Settings, event: CacheEvent) -> bool:
    nodes = (await read_directory(session, config)).receivers
    if not nodes:
        return False
    delivery = SettingsDeliveryEvent
    applied = await session.scalars(
        select(delivery.node_id)
        .where(
            delivery.resource == event.resource,
            delivery.source_epoch == event.source_epoch,
            delivery.revision >= event.revision,
            delivery.node_id.in_(nodes),
            delivery.applied_at.is_not(None),
        )
        .distinct()
    )
    return nodes.issubset(set(applied))


async def stage_cache_events(
    session: AsyncSession,
    site: SiteSettings,
    resource: CacheResource,
    revision: int,
    changes: tuple[CacheChange, ...],
    *,
    node_id: str | None = None,
) -> None:
    # Use the committed catalog so API replicas on different builds stage the same deliveries.
    subscribers = cache_event_subscribers(site.data)
    active = enabled_ids(site.data)
    hooks = [
        (item["info"]["id"], phase, title)
        for item in site.data.get(CATALOG_KEY, [])
        if resource == "public-content" and item["info"]["id"] in active
        for phase, title in item.get("publication", {}).items()
    ]
    now = datetime.now(UTC)
    for change in changes:
        identity = uuid5(
            NAMESPACE_URL,
            f"everunfold:cache:{site.source_epoch}:{resource}:{revision}:"
            f"{node_id}:{change.reason}:{change.content_id}",
        )
        event = CacheEvent(
            id=identity,
            source_epoch=site.source_epoch,
            resource=resource,
            revision=revision,
            occurred_at=now,
            reason=change.reason,
            node_id=node_id,
            content_id=change.content_id,
            paths=tuple(dict.fromkeys(change.paths)),
        )
        await session.execute(
            insert(CacheEventRecord)
            .values(id=identity, data=event.model_dump(mode="json"))
            .on_conflict_do_nothing()
        )
        if change.content_id:
            session.info.setdefault("publication_ids", {})[change.content_id] = identity
        for plugin_id, phase, title in hooks:
            if phase == "withdrawn" and change.reason != "content_withdrawn":
                continue
            await session.execute(
                insert(CacheEventDelivery)
                .values(
                    event_id=identity,
                    plugin_id=f"{phase}:{plugin_id}",
                    available_at=now,
                    progress={"title": title, "phase": phase},
                )
                .on_conflict_do_nothing()
            )
        if subscribers:
            await session.execute(
                insert(CacheEventDelivery)
                .values(
                    [
                        {"event_id": identity, "plugin_id": plugin, "available_at": now}
                        for plugin in subscribers
                    ]
                )
                .on_conflict_do_nothing()
            )


@dataclass(frozen=True)
class Claim:
    event: CacheEvent
    plugin_id: str
    lease: UUID
    handler: CacheEventHandler | PublicationStep


async def claim_delivery(session: AsyncSession, config: Settings) -> tuple[bool, Claim | None]:
    now = datetime.now(UTC)
    row = await session.scalar(
        select(CacheEventDelivery)
        .where(
            CacheEventDelivery.status == "pending",
            CacheEventDelivery.available_at <= now,
            or_(CacheEventDelivery.lease_until.is_(None), CacheEventDelivery.lease_until <= now),
        )
        .order_by(
            CacheEventDelivery.available_at,
            CacheEventDelivery.event_id,
            CacheEventDelivery.plugin_id,
        )
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if row is None:
        return False, None
    record = await session.get(CacheEventRecord, row.event_id)
    assert record is not None
    event = CacheEvent.model_validate(record.data)
    site = await session.get(SiteSettings, 1)
    phase, _, owner = row.plugin_id.rpartition(":")
    availability = plugin_availability(site.data if site else {}, plugin_catalog())
    plugin = availability.ready.get(owner)
    handler = (
        (plugin.publication.get(phase) if phase else plugin.cache_event_handler) if plugin else None
    )
    if (
        site is None
        or site.source_epoch != event.source_epoch
        or owner not in availability.enabled
        or (not phase and owner not in cache_event_subscribers(site.data))
    ):
        row.status, row.error = "skipped", "inactive_source_or_plugin"
    elif row.attempts >= config.outbox.max_attempts:
        row.status, row.error = "failed", "attempts_exhausted"
    elif phase == "synced" and not await synced(session, config, event):
        row.available_at = now + timedelta(seconds=2)
        row.error = "awaiting_sync"
    elif handler is None:
        # A Worker may still be on the previous plugin build during a rolling update.
        row.available_at = now + timedelta(seconds=60)
        row.error = "plugin_build_unavailable"
    else:
        lease = uuid4()
        row.error = None
        row.attempts += 1
        row.lease_id = lease
        row.lease_until = now + timedelta(seconds=30)
        await session.commit()
        return True, Claim(event, row.plugin_id, lease, handler)
    row.lease_id = row.lease_until = None
    await session.commit()
    return True, None


async def invoke(database: Database, config: Settings, claim: Claim) -> None:
    step = claim.handler
    if not isinstance(step, PublicationStep):
        await step(claim.event)
        return

    async def report(message: str, completed: int = 0, total: int = 0) -> None:
        if not 0 <= completed <= total or len(message) > 160:
            raise ValueError("Invalid publication progress")
        async with database.session() as session:
            row = await session.get(
                CacheEventDelivery, (claim.event.id, claim.plugin_id), with_for_update=True
            )
            if not row or row.lease_id != claim.lease:
                raise RuntimeError("Lost publication lease")
            row.progress = {
                **(row.progress or {}),
                "message": message,
                "completed": completed,
                "total": total,
            }
            await session.commit()

    await step.handler(PublicationContext(claim.event, step.phase, config, report))


async def deliver_cache_events(config: Settings) -> dict[str, int]:
    database = Database(config.database.url.get_secret_value())
    completed = 0
    try:
        for _ in range(min(config.outbox.batch_size, 8)):
            async with database.session() as session:
                found, claim = await claim_delivery(session, config)
            if not found:
                break
            if claim is None:
                continue
            error = None
            message = None
            permanent = False
            try:
                async with asyncio.timeout(10):
                    await invoke(database, config, claim)
            except PublicationFailure as exc:
                error = "publication_failed"
                message = str(exc)[:160]
                permanent = not exc.retryable
            except TimeoutError:
                error = "handler_timeout"
            except Exception:
                error = "handler_failed"
            async with database.session() as session:
                row = await session.get(
                    CacheEventDelivery, (claim.event.id, claim.plugin_id), with_for_update=True
                )
                if row is None or row.lease_id != claim.lease:
                    continue
                row.lease_id = row.lease_until = None
                row.error = error
                if error and row.progress:
                    row.progress = {
                        **row.progress,
                        "message": message
                        or ("请求超时" if error == "handler_timeout" else "插件执行失败"),
                    }
                if error is None:
                    row.status = "delivered"
                    completed += 1
                elif permanent or row.attempts >= config.outbox.max_attempts:
                    row.status = "failed"
                else:
                    row.available_at = datetime.now(UTC) + timedelta(
                        seconds=min(
                            2 ** min(row.attempts, 16), config.outbox.retry_max_delay_seconds
                        )
                    )
                await session.commit()
        return {"completed": completed}
    finally:
        await database.close()
