from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.config import MediaMirrorConfig, MediaMirrorTarget
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.settings.defaults import public_settings
from app.modules.settings.media_mirror import require_media_mirror_admin
from app.modules.settings.media_mirror_schemas import (
    MIRROR_SETTINGS_KEY,
    StoredMediaMirrorSettings,
    configured_media_mirror,
)
from app.modules.settings.schemas import CachePolicy, SavePolicy


def test_saved_targets_override_deployment_without_entering_public_settings() -> None:
    deployment = MediaMirrorConfig(
        targets={
            "receiver": MediaMirrorTarget(
                receiver_url="https://mirror.example.test", token_env="DEPLOYED_TOKEN"
            )
        }
    )
    assert configured_media_mirror({}, deployment).settings == deployment
    saved = StoredMediaMirrorSettings(revision=2, settings=MediaMirrorConfig())
    data = {MIRROR_SETTINGS_KEY: saved.model_dump(mode="json")}
    assert configured_media_mirror(data, deployment) == saved
    assert MIRROR_SETTINGS_KEY not in public_settings(data).model_dump(mode="json")


@pytest.mark.parametrize(
    "value",
    ["/", "/admin/files", "/_next", "/API/images", "//files", "assets", "/a/..", "/a/%2e", "/a/"],
)
def test_media_mirror_prefix_rejects_noncanonical_and_reserved_paths(value: str) -> None:
    with pytest.raises(ValidationError):
        CachePolicy(media_mirror_public_prefix=value)


def test_cache_policy_distinguishes_inheriting_disabling_and_omitting() -> None:
    field = "media_mirror_public_prefix"
    inherited = SavePolicy.model_validate({"expected_revision": 1, "value": {field: None}})
    assert field in inherited.value.model_fields_set
    assert field not in inherited.value.model_dump(mode="json")
    legacy = SavePolicy.model_validate({"expected_revision": 1, "value": {}})
    assert field not in legacy.value.model_fields_set
    assert CachePolicy(media_mirror_public_prefix="").model_dump(mode="json")[field] == ""
    assert CachePolicy(media_mirror_public_prefix="/assets/media").media_mirror_public_prefix == (
        "/assets/media"
    )


def test_editing_media_mirror_requires_an_administrator_browser_session() -> None:
    user = Actor(uuid4(), "user", "User", "user", {"settings:write": "all"})
    key = Actor(uuid4(), "admin", "Admin", "admin", {"settings:write": "all"}, "api_key")
    for actor in (user, key):
        with pytest.raises(AuthFailure) as rejected:
            require_media_mirror_admin(actor)
        assert rejected.value.status == 403
    require_media_mirror_admin(Actor(uuid4(), "admin", "Admin", "admin", {}))
