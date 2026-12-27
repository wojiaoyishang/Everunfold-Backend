"""Leased outbox delivery. HTTP happens after the claim transaction commits."""

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2 as httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import Database
from app.modules.content.models import SiteSettings
from app.modules.content.publication_models import ContentRelease
from app.modules.content.publication_schemas import ContentReceipt
from app.modules.notifications.events import publish_event
from app.modules.settings.models import SettingsDeliveryEvent
from app.modules.settings.node_registry import read_targets
from app.modules.settings.schemas import DeliveryReceipt


async def delivery_payload(
    session: AsyncSession, row: SettingsDeliveryEvent
) -> dict[str, Any] | None:
    """Resolve the committed release, never substitute the current site head."""
    if row.resource != "public-content" or row.payload.get("release_ref") is not True:
        return row.payload
    snapshot = await session.scalar(
        select(ContentRelease.snapshot).where(
            ContentRelease.source_epoch == row.source_epoch,
            ContentRelease.revision == row.revision,
        )
    )
    if (
        snapshot is None
        or snapshot.get("generation") != row.revision
        or snapshot.get("source_epoch") != str(row.source_epoch)
    ):
        return None
    return {
        "protocol": "content-1",
        "node_id": row.node_id,
        "source_epoch": str(row.source_epoch),
        "resource": row.resource,
        "revision": row.revision,
        "value": snapshot,
    }


async def _fail(session: AsyncSession, row: SettingsDeliveryEvent, error: str) -> None:
    row.error = error
    row.lease_id = row.lease_until = None
    await publish_event(
        session,
        event_type="settings.delivery_failed",
        dedupe_key=f"settings-delivery-failed:{row.id}",
        resource_type="settings-delivery",
        resource_id=str(row.id),
        actor_id=None,
        data={
            "node": {"id": row.node_id},
            "settings": {"resource": row.resource},
            "failure": {"reason": error},
            "admin": {"url": "/admin/settings"},
        },
    )


async def deliver_batch(config: Settings) -> int:
    database = Database(config.database.url.get_secret_value())
    completed = 0
    try:
        from app.modules.content.publication import ContentPublication
        from app.modules.content.timed_projection import refresh_opened_content

        async with database.session_factory() as session:
            opened = await refresh_opened_content(session, config)
            if not opened and await ContentPublication(session, config).stage_legacy_cover_repair():
                await session.commit()
        for _ in range(config.outbox.batch_size):
            now = datetime.now(UTC)
            lease = uuid.uuid4()
            async with database.session_factory() as session:
                targets = await read_targets(session, config)
                receivers = [
                    node
                    for node, target in targets.items()
                    if target.enabled and target.settings_receiver_url
                ]
                if not receivers:
                    break
                row = await session.scalar(
                    select(SettingsDeliveryEvent)
                    .where(
                        SettingsDeliveryEvent.applied_at.is_(None),
                        SettingsDeliveryEvent.error.is_distinct_from("node_inactive"),
                        SettingsDeliveryEvent.node_id.in_(receivers),
                        SettingsDeliveryEvent.next_attempt_at <= now,
                        or_(
                            SettingsDeliveryEvent.attempts < config.outbox.max_attempts,
                            SettingsDeliveryEvent.lease_until < now,
                        ),
                        or_(
                            SettingsDeliveryEvent.lease_until.is_(None),
                            SettingsDeliveryEvent.lease_until < now,
                        ),
                    )
                    .order_by(SettingsDeliveryEvent.next_attempt_at)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
                if row is None:
                    break
                event_id, node_id = row.id, row.node_id
                current_epoch = await session.scalar(
                    select(SiteSettings.source_epoch).where(SiteSettings.id == 1)
                )
                if current_epoch != row.source_epoch:
                    row.lease_id = row.lease_until = None
                    row.error = "source_epoch_changed"
                    row.attempts = config.outbox.max_attempts
                    await session.commit()
                    continue
                # A worker can die after the receiver committed but before recording its ACK.
                # Replay that exact version once for an idempotent receipt. If that worker also
                # dies, close the lease and emit the same deduplicated failure as a normal retry.
                if row.attempts > config.outbox.max_attempts:
                    await _fail(session, row, "execution_lease_expired")
                    await session.commit()
                    continue
                row.lease_id = lease
                row.lease_until = now + timedelta(
                    seconds=max(
                        config.outbox.lease_seconds, config.outbox.request_timeout_seconds + 10
                    )
                )
                row.attempts += 1
                await session.commit()
            error: str | None = None
            # Deletion or rebinding revokes the lease. Recheck immediately before dispatch.
            async with database.session_factory() as session:
                payload = await delivery_payload(session, row)
                target = (await read_targets(session, config)).get(node_id)
                active_lease = await session.scalar(
                    select(SettingsDeliveryEvent.lease_id).where(
                        SettingsDeliveryEvent.id == event_id
                    )
                )
            if active_lease != lease:
                continue
            secret = target.token(config, node_id, "outbound") if target else ""
            if payload is None:
                error = "content_release_unavailable"
            elif (
                not target
                or not target.enabled
                or not target.settings_receiver_url
                or len(secret) < 32
            ):
                error = "node_not_configured"
            else:
                encoded = json.dumps(
                    payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode()
                expected_digest = hashlib.sha256(encoded).hexdigest()
                try:
                    async with httpx.AsyncClient(
                        follow_redirects=False,
                        trust_env=False,
                        timeout=httpx.Timeout(
                            config.outbox.request_timeout_seconds,
                            connect=config.outbox.connect_timeout_seconds,
                        ),
                    ) as client:
                        response = await client.post(
                            target.settings_receiver_url
                            + (
                                "/internal/cache/v1/apply"
                                if payload["resource"] == "public-content"
                                else "/internal/settings/apply"
                            ),
                            content=encoded,
                            headers={
                                "Content-Type": "application/json",
                                "Authorization": "Bearer " + secret,
                            },
                        )
                    if response.status_code != 200 or len(response.content) > 8192:
                        error = f"receiver_http_{response.status_code}"
                    else:
                        receipt = (
                            ContentReceipt.model_validate(response.json())
                            if payload["resource"] == "public-content"
                            else DeliveryReceipt.model_validate(response.json())
                        )
                        if (
                            receipt.node_id != node_id
                            or receipt.source_epoch != payload["source_epoch"]
                            or receipt.resource != payload["resource"]
                            or receipt.revision != payload["revision"]
                            or receipt.digest != expected_digest
                        ):
                            error = "invalid_receipt"
                except (httpx.TransportError, ValueError, KeyError):
                    error = "delivery_unavailable"
            async with database.session_factory() as session:
                row = await session.get(SettingsDeliveryEvent, event_id, with_for_update=True)
                # A timed-out worker may not acknowledge a new owner's lease.
                if row is None or row.lease_id != lease:
                    continue
                row.lease_id = None
                row.lease_until = None
                row.error = error
                if error is None:
                    row.applied_at = datetime.now(UTC)
                    completed += 1
                else:
                    row.next_attempt_at = datetime.now(UTC) + timedelta(
                        seconds=min(
                            2 ** min(row.attempts, 16), config.outbox.retry_max_delay_seconds
                        )
                    )
                    if row.attempts >= config.outbox.max_attempts:
                        await _fail(session, row, error)
                await session.commit()
        return completed
    finally:
        await database.close()
