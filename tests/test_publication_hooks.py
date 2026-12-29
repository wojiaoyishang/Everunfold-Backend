from datetime import UTC, datetime
from uuid import uuid4

import httpx2 as httpx
import pytest
from sqlalchemy import update

from app.core.config import FrontendConfig, Settings
from app.core.database import Base, Database
from app.core.plugins.loader import PluginCatalog, plugin_catalog
from app.modules.content.models import SiteSettings
from app.modules.settings import cache_events as events
from app.modules.settings.cache_event_schema import CacheChange
from app.modules.settings.models import (
    CacheEventDelivery,
    CacheEventRecord,
    FrontendNodeRegistry,
    SettingsDeliveryEvent,
)
from app.plugins.cloudflare_cache.purge import Binding, PublicationFailure, send, urls


@pytest.mark.anyio
async def test_custom_hostname_and_purge_errors() -> None:
    b = Binding(hostname="blog.example", zone="saas.example", zone_id="a" * 32)
    files = urls(b, ("/文章", "/%E6%96%87%E7%AB%A0"), ("/en",))
    assert files == [
        "https://blog.example/%E6%96%87%E7%AB%A0",
        "https://blog.example/en/%E6%96%87%E7%AB%A0",
    ]
    with pytest.raises(PublicationFailure):
        urls(b, ("//elsewhere",), ())
    for status in (200, 403, 429):

        def respond(request: httpx.Request, code: int = status) -> httpx.Response:
            assert request.url.path == f"/client/v4/zones/{b.zone_id}/purge_cache"
            assert b"purge_everything" not in request.content
            return httpx.Response(code, json={"success": code == 200})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            if status == 200:
                await send(client, b, "test", files)
            else:
                with pytest.raises(PublicationFailure) as error:
                    await send(client, b, "test", files)
                assert error.value.retryable == (status == 429)


@pytest.mark.anyio
async def test_two_nodes_and_lease(
    disposable_postgres: str, test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(disposable_postgres)
    tables = (
        SiteSettings,
        CacheEventDelivery,
        CacheEventRecord,
        SettingsDeliveryEvent,
        FrontendNodeRegistry,
    )
    node = FrontendConfig(
        enabled=True,
        settings_receiver_url="http://127.0.0.1:3000",
        nextjs_to_fastapi_token_env="TEST_NODE_A",
        fastapi_to_nextjs_token_env="TEST_NODE_B",
    )
    config = test_settings.model_copy(update={"frontends": {"main": node, "remote": node}})
    catalog = PluginCatalog(
        tuple(p.resolve() for p in plugin_catalog().plugins if p.info.id == "core.cloudflare-cache")
    )
    monkeypatch.setattr(events, "plugin_catalog", lambda: catalog)
    epoch = uuid4()
    now = datetime.now(UTC)

    def ack(node_id: str, rev: int) -> SettingsDeliveryEvent:
        return SettingsDeliveryEvent(
            node_id=node_id,
            resource="public-content",
            revision=rev,
            source_epoch=epoch,
            payload={},
            applied_at=now,
        )

    try:
        async with db.engine.begin() as c:
            await c.run_sync(
                Base.metadata.create_all,
                tables=[Base.metadata.tables[t.__tablename__] for t in tables],
            )
        async with db.session() as session:
            site = SiteSettings(
                id=1,
                data={"_backend_plugins": catalog.snapshot()},
                source_epoch=epoch,
                content_generation=12,
            )
            session.add_all([site, ack("main", 12), ack("remote", 11)])
            await events.stage_cache_events(
                session,
                site,
                "public-content",
                12,
                (CacheChange("content_updated", uuid4(), ("/new",)),),
            )
            await session.commit()
            assert await events.claim_delivery(session, config) == (True, None)
            session.add(ack("remote", 13))
            await session.execute(update(CacheEventDelivery).values(available_at=now))
            await session.commit()
            _, claim = await events.claim_delivery(session, config)
            assert claim and claim.plugin_id == "synced:core.cloudflare-cache"
            assert await events.claim_delivery(session, config) == (False, None)
    finally:
        await db.close()
