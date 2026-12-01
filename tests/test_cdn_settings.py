import asyncio
import hashlib
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from httpx2 import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import select

from app.core.config import MediaConfig, Settings
from app.core.database import Base
from app.core.runtime import Runtime
from app.entrypoints.api import create_app
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings
from app.modules.media.models import MediaAsset
from app.modules.media.storage import LocalObjectStorage
from app.modules.settings.cdn import require_cdn_admin, save_cdn
from app.modules.settings.cdn_schemas import (
    PLUGIN_ID,
    STORE_KEY,
    CdnFrontend,
    CdnMedia,
    CdnPublic,
    CdnSettings,
    SaveCdnSettings,
    configured_cdn,
)
from app.modules.settings.defaults import public_settings, stored_settings
from app.modules.settings.models import (
    CacheEventRecord,
    FrontendNodeRegistry,
    SettingsAudit,
    SettingsDeliveryEvent,
    TranslationOverride,
)
from app.modules.settings.schemas import PublicSettings, SaveSettings, SettingsDelivery
from app.modules.settings.service import SettingsService


@pytest.mark.parametrize(
    "prefix",
    [
        "http://cdn.example.test",
        "https://user:password@cdn.example.test",
        "https://cdn.example.test?token=test",
        "https://cdn.example.test#asset",
        "https://cdn.example.test/assets/../other",
        "https://cdn.example.test/assets/%2e%2e",
        "https://cdn.example.test\\alternate",
    ],
)
def test_cdn_rejects_unsafe_or_ambiguous_prefixes(prefix: str) -> None:
    with pytest.raises(ValidationError):
        CdnMedia(images=prefix)
    with pytest.raises(ValidationError):
        CdnFrontend(theme=prefix)


def test_cdn_projection_contains_only_active_rules() -> None:
    defaults = public_settings({})
    assert "cdn" not in defaults.model_dump(mode="json")
    config = {
        "cdn_config": {
            "revision": 7,
            "settings": {
                "enabled": True,
                "media": {"images": "https://images.example.test"},
                "frontend": {
                    "javascript": "https://scripts.example.test/assets/",
                    "theme": "https://static.example.test/themes/",
                },
            },
        },
        "extensions": {"enabled_plugins": ["core.cdn"]},
    }
    projected = public_settings(config)
    assert projected.cdn is not None
    assert projected.cdn.javascript == "https://scripts.example.test/assets"
    assert projected.cdn.theme == "https://static.example.test/themes"
    assert projected.cdn.media is not None
    assert projected.cdn.media.images == "https://images.example.test"
    # The generic settings form cannot overwrite the CDN configuration.
    projected.cdn.javascript = "https://other.example.test"
    projected.cdn.media.images = "https://other.example.test"
    assert configured_cdn(stored_settings(config, projected)) == configured_cdn(config)
    assert public_settings({**config, "extensions": {"enabled_plugins": []}}).cdn is None
    assert (
        public_settings({**config, "cdn_config": {"settings": CdnSettings().model_dump()}}).cdn
        is None
    )


def test_cdn_old_projection_does_not_gain_unconfigured_fields() -> None:
    old = CdnPublic.model_validate({"javascript": "https://static.example.test"})
    assert old.theme == ""
    assert old.media is None
    assert old.media_base_url is None
    assert "theme" not in old.model_dump(mode="json")
    assert "media" not in old.model_dump(mode="json")
    assert "media_base_url" not in old.model_dump(mode="json")


def test_cdn_public_media_base_accepts_the_published_backend_origin() -> None:
    assert CdnPublic(media_base_url="/media").media_base_url == "/media"
    origin = "https://media.example.test/uploads"
    assert CdnPublic(media_base_url=origin + "/").media_base_url == origin
    for bad in (
        "//media.example.test/uploads",
        "https://token@media.example.test/uploads",
        "https://media.example.test/uploads?secret=test",
        "https://media.example.test/uploads#",
    ):
        with pytest.raises(ValidationError):
            CdnPublic(media_base_url=bad)


def test_cdn_media_delivery_uses_the_registered_type_and_audio_suffix() -> None:
    configured = CdnMedia(
        images="https://images.example.test",
        videos="https://video.example.test",
        audio="https://audio.example.test",
        fonts="https://fonts.example.test",
        attachments="https://files.example.test",
    )
    assert configured.for_asset("image/png", "file.mp3") == configured.images
    assert configured.for_asset("video/mp4", "file.mp4") == configured.videos
    assert configured.for_asset("audio/mpeg", "file.mp3") == configured.audio
    assert configured.for_asset("application/octet-stream", "file.MP3") == configured.audio
    assert configured.for_asset("font/woff2", "file.woff2") == configured.fonts
    assert configured.for_asset("application/octet-stream", "file.pdf") == configured.attachments


def test_cdn_requires_an_administrator_browser_session() -> None:
    user = Actor(uuid4(), "test", "test", "user", {"settings:write": "all"})
    key = Actor(uuid4(), "test", "test", "admin", {"settings:write": "all"}, "api_key")
    for actor in (user, key):
        with pytest.raises(AuthFailure) as rejected:
            require_cdn_admin(actor)
        assert rejected.value.status == 403
    require_cdn_admin(Actor(uuid4(), "admin", "admin", "admin", {}))


def test_cdn_media_redirect_uses_the_configured_object_root(
    tmp_path: Path, test_settings: Settings, disposable_postgres: str
) -> None:
    config = Settings.model_validate(
        {
            **test_settings.model_dump(),
            "database": {"url": disposable_postgres},
            "media": {
                "uploads_path": str(tmp_path / "originals"),
                "base_url": "https://media.example.test/library",
            },
            "frontends": {
                "web": {
                    "enabled": True,
                    "settings_receiver_url": "https://private-receiver.example.test",
                    "nextjs_to_fastapi_token_env": "TEST_FROM_WEB",
                    "fastapi_to_nextjs_token_env": "TEST_TO_WEB",
                }
            },
        }
    )
    asyncio.run(_check_cdn_media_redirect(config))


async def _check_cdn_media_redirect(config: Settings) -> None:
    runtime = Runtime.create(config)
    db = runtime.database
    actor = Actor(uuid4(), "operator", "Operator", "admin", {})
    asset_id = uuid4()
    key = f"2026/11/{asset_id}/original.webp"
    payload = b"fixture original"
    digest = hashlib.sha256(payload).hexdigest()
    storage = LocalObjectStorage(config.uploads_directory)
    storage.publish(key, payload, digest)
    try:
        async with db.engine.begin() as connection:
            await connection.run_sync(
                Base.metadata.create_all,
                tables=[
                    Base.metadata.tables[model.__tablename__]
                    for model in (
                        SiteSettings,
                        MediaAsset,
                        SettingsAudit,
                        CacheEventRecord,
                        TranslationOverride,
                        SettingsDeliveryEvent,
                        FrontendNodeRegistry,
                    )
                ],
            )
        async with db.session() as session, session.begin():
            session.add(SiteSettings(id=1, data={"extensions": {"enabled_plugins": []}}))
            session.add(
                MediaAsset(
                    id=asset_id,
                    uploader_id=actor.id,
                    object_key=key,
                    filename="original.webp",
                    mime="image/webp",
                    size=len(payload),
                    status="ready",
                    sha256=digest,
                )
            )

        application = create_app(config)
        application.state.runtime = runtime
        async with AsyncClient(
            transport=ASGITransport(app=application),
            base_url="http://testserver",
            follow_redirects=False,
        ) as client:
            media_path = f"/media/{key}"
            unconfigured = await client.get(media_path)
            assert unconfigured.status_code == 200
            assert unconfigured.content == payload

            prefix = "https://cdn.example.test/uploads"
            async with db.session() as session:
                await save_cdn(
                    SettingsService(session, config),
                    actor,
                    SaveCdnSettings(
                        expected_revision=0,
                        settings=CdnSettings(enabled=True, media=CdnMedia(images=prefix + "/")),
                    ),
                )
            managed = await client.get(media_path)
            assert managed.status_code == 307
            assert managed.headers["location"] == f"{prefix}/{key}"
            assert managed.headers["cache-control"] == "no-store"

            async with db.session() as session:
                event = await session.scalar(select(SettingsDeliveryEvent))
                assert event is not None and event.node_id == "web" and event.revision == 2
                value = SettingsDelivery.model_validate(event.payload).value
                assert isinstance(value, PublicSettings) and value.cdn is not None
                assert value.cdn.media is not None and value.cdn.media.images == prefix
                assert value.cdn.media_base_url == config.media_base_url
                assert "private-receiver.example.test" not in value.model_dump_json()
                ambiguous = config.model_copy(
                    update={"media": MediaConfig(base_url=f"{config.media_base_url}#")}
                )
                state = await SettingsService(session, ambiguous).state()
                assert state.value.cdn is not None and state.value.cdn.media_base_url is None

                change = SaveCdnSettings(
                    expected_revision=1,
                    settings=CdnSettings(
                        enabled=True,
                        media=CdnMedia(images=prefix),
                        frontend=CdnFrontend(theme="https://static.example.test/themes"),
                    ),
                )
                saved = await save_cdn(SettingsService(session, config), actor, change)
                assert saved.revision == 2
                event = await session.scalar(
                    select(SettingsDeliveryEvent).where(SettingsDeliveryEvent.revision == 3)
                )
                assert event is not None
                value = SettingsDelivery.model_validate(event.payload).value
                assert isinstance(value, PublicSettings) and value.cdn is not None
                assert value.cdn.theme == "https://static.example.test/themes"
                generic = value.model_copy(deep=True)
                assert generic.cdn is not None
                generic.cdn.theme = "https://not-the-cdn.example.test"
                generic.cdn.media_base_url = "https://not-the-media.example.test"
                state = await SettingsService(session, config).save(
                    SaveSettings(expected_revision=3, value=generic), actor.id
                )
                assert state.revision == 3 and state.value.cdn == value.cdn

            for direct in [
                await client.get(media_path, params={"source": "original"}),
                await client.get(media_path, headers={"authorization": "Bearer test"}),
            ]:
                assert direct.status_code == 200
                assert direct.content == payload
                assert "location" not in direct.headers

            origin = await client.get(f"/_cdn/origin/media/{key}", headers={"range": "bytes=0-2"})
            assert origin.status_code == 206
            assert origin.content == payload[:3]
            assert origin.headers["access-control-allow-origin"] == "*"

            async with db.session() as session, session.begin():
                site = await session.get(SiteSettings, 1)
                assert site is not None
                site.data = {
                    STORE_KEY: site.data[STORE_KEY],
                    "extensions": {"enabled_plugins": [PLUGIN_ID]},
                }
            legacy = await client.head(media_path)
            assert legacy.status_code == 307
            assert legacy.headers["location"] == managed.headers["location"]

            storage.remove(key, digest)
            missing = await client.get(media_path)
            assert missing.status_code == 404
            assert "location" not in missing.headers

            storage.publish(key, payload, digest)
            async with db.session() as session, session.begin():
                asset = await session.get(MediaAsset, asset_id)
                assert asset is not None
                asset.deleted_at = datetime.now(UTC)
            deleted = await client.get(media_path)
            assert deleted.status_code == 404
            assert "location" not in deleted.headers
    finally:
        await runtime.close()
