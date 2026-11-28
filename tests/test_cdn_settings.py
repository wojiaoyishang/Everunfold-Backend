from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.settings.cdn import require_cdn_admin
from app.modules.settings.cdn_schemas import CdnMedia, CdnSettings, configured_cdn
from app.modules.settings.defaults import public_settings, stored_settings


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


def test_cdn_projection_only_contains_active_frontend_rules() -> None:
    defaults = public_settings({})
    assert "cdn" not in defaults.model_dump(mode="json")
    config = {
        "cdn_config": {
            "revision": 7,
            "settings": {
                "enabled": True,
                "media": {"images": "https://images.example.test"},
                "frontend": {"javascript": "https://scripts.example.test/assets/"},
            },
        },
        "extensions": {"enabled_plugins": ["core.cdn"]},
    }
    projected = public_settings(config)
    assert projected.cdn is not None
    assert projected.cdn.javascript == "https://scripts.example.test/assets"
    assert "images.example.test" not in projected.model_dump_json()
    # The generic settings form cannot overwrite the CDN configuration.
    projected.cdn.javascript = "https://other.example.test"
    assert configured_cdn(stored_settings(config, projected)) == configured_cdn(config)
    assert public_settings({**config, "extensions": {"enabled_plugins": []}}).cdn is None
    assert (
        public_settings({**config, "cdn_config": {"settings": CdnSettings().model_dump()}}).cdn
        is None
    )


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
