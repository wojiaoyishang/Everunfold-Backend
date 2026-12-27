"""An interrupted rollout must preserve the exact bytes used for receiver ACKs."""

import asyncio
import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx2 as httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select

from app.core.config import DatabaseConfig, FrontendConfig, Settings
from app.core.database import Database
from app.modules.content.publication import ContentPublication
from app.modules.content.publication_schemas import ContentDelivery
from app.modules.notifications.models import NotificationEvent
from app.modules.settings.delivery import deliver_batch
from app.modules.settings.models import SettingsDeliveryEvent


def test_legacy_payload_expired_lease_and_rollback(
    disposable_postgres: str, test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = FrontendConfig(
        enabled=True,
        settings_receiver_url="http://127.0.0.1:3000",
        nextjs_to_fastapi_token_env="TEST_NODE_A",
        fastapi_to_nextjs_token_env="TEST_NODE_B",
    )
    monkeypatch.setenv("TEST_NODE_B", secrets.token_hex(32))
    config = test_settings.model_copy(
        update={
            "frontends": dict.fromkeys(["main", "legacy", "expired"], node),
            "database": DatabaseConfig.model_validate({"url": disposable_postgres}),
        }
    )
    alembic = Config(str(Path(__file__).resolve().parents[1] / "migrations/alembic.ini"))
    alembic.attributes["settings"] = config
    command.upgrade(alembic, "head")
    expected = {}
    received = []

    async def receive(self, url, *, content, headers):
        assert url.endswith("/internal/cache/v1/apply")
        value = json.loads(content)
        name = value["node_id"]
        assert value == expected[name]
        received.append(name)
        return httpx.Response(
            200,
            json={
                **{key: value[key] for key in ("resource", "node_id", "source_epoch", "revision")},
                "digest": hashlib.sha256(content).hexdigest(),
                "durable": True,
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", receive)

    async def dispatch() -> None:
        db = Database(disposable_postgres)
        try:
            async with db.session_factory() as session:
                release = await ContentPublication(session, config).stage()
                for event in await session.scalars(select(SettingsDeliveryEvent)):
                    assert event.payload == {"release_ref": True}
                    wire = ContentDelivery(
                        node_id=event.node_id,
                        source_epoch=str(release.source_epoch),
                        revision=release.revision,
                        value=release.snapshot,
                    ).model_dump(mode="json")
                    expected[event.node_id] = wire
                    if event.node_id == "legacy":
                        event.payload = wire
                    else:
                        event.attempts = config.outbox.max_attempts + int(
                            event.node_id == "expired"
                        )
                        event.lease_id = uuid4()
                        event.lease_until = datetime.now(UTC) - timedelta(minutes=1)
                await session.commit()
            assert await deliver_batch(config) == 2
            assert await deliver_batch(config) == 0
            assert sorted(received) == ["legacy", "main"]
            async with db.session_factory() as session:
                failed = await session.scalar(
                    select(SettingsDeliveryEvent).where(SettingsDeliveryEvent.node_id == "expired")
                )
                assert failed.lease_id is None and failed.lease_until is None
                assert failed.error == "execution_lease_expired"
                assert list(await session.scalars(select(NotificationEvent.event_type))) == [
                    "settings.delivery_failed"
                ]
        finally:
            await db.close()

    async def verify_downgrade() -> None:
        db = Database(disposable_postgres)
        try:
            async with db.session_factory() as session:
                assert {
                    row.node_id: row.payload
                    for row in await session.scalars(select(SettingsDeliveryEvent))
                } == expected
        finally:
            await db.close()

    asyncio.run(dispatch())
    command.downgrade(alembic, "0076_glossary_articles")
    asyncio.run(verify_downgrade())
