from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.config import MediaMirrorConfig
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.settings.defaults import public_settings
from app.modules.settings.media_mirror import require_media_mirror_admin
from app.modules.settings.media_mirror_schemas import SyncMediaMirror
from app.modules.settings.schemas import CachePolicy, SavePolicy


def test_legacy_mirror_targets_are_inert_and_commands_do_not_accept_urls() -> None:
    old = {"targets": {"former": {"receiver_url": "https://retired.invalid", "token_env": "OLD"}}}
    assert MediaMirrorConfig.model_validate(old) == MediaMirrorConfig()
    assert "_media_mirror" not in public_settings({"_media_mirror": old}).model_dump()
    with pytest.raises(ValidationError):
        SyncMediaMirror.model_validate({"source_epoch": uuid4(), "expected_revision": 1, **old})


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
