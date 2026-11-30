from collections.abc import AsyncIterator, Iterator
from contextlib import closing, contextmanager
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import MediaMirrorConfig, Settings
from app.entrypoints.api import create_app
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.settings import router as settings_router
from app.modules.settings.defaults import public_settings
from app.modules.settings.media_mirror import require_media_mirror_admin
from app.modules.settings.media_mirror_schemas import (
    MediaMirrorNode,
    MediaMirrorNodeStatus,
    MediaMirrorReceiverSettings,
    MediaMirrorSenderSettings,
    MediaMirrorSettingsState,
    MirrorReadiness,
    SyncMediaMirror,
)
from app.modules.settings.media_mirror_targets import Destination
from app.modules.settings.schemas import CachePolicy, SavePolicy
from app.modules.settings.service import SettingsService
from tools.export_settings_contract import build_schema

MEDIA_MIRROR_PATH = "/v1/admin/settings/media-mirror"


@contextmanager
def _media_mirror_client(settings: Settings, actor: Actor) -> Iterator[TestClient]:
    application = create_app(settings)
    application.state.runtime = object()

    async def access() -> AsyncIterator[settings_router.Access]:
        async with AsyncSession() as session:
            yield settings_router.Access(SettingsService(session, settings), actor)

    application.dependency_overrides[settings_router.access] = access
    # Use the real HTTP handlers without starting process resources or connecting to storage.
    with closing(TestClient(application)) as client:
        yield client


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


@pytest.mark.parametrize(
    "directory", ["/tmp", "../files", "a/../b", "C:\\media", "//share", "con", "a//b", "a/"]
)
def test_receiver_location_is_confined_and_portable(directory: str) -> None:
    with pytest.raises(ValidationError):
        MediaMirrorReceiverSettings(receive_directory=directory)


def test_resource_paths_do_not_change_pairing_or_accept_transport_options() -> None:
    opts = MediaMirrorReceiverSettings(receive_directory="archive/library", public_prefix="/files")
    assert MediaMirrorReceiverSettings().public_prefix is None
    assert MediaMirrorReceiverSettings(public_prefix="").public_prefix == ""
    for extra in (
        {"public_prefix": "/internal/media"},
        {"receiver_url": "https://retired.invalid"},
    ):
        with pytest.raises(ValidationError):
            MediaMirrorReceiverSettings.model_validate(extra)
    original = Destination("http://127.0.0.1:3000", "test")
    moved = Destination(original.origin, original.token, opts.receive_directory)
    assert original.scan_binding == original.origin
    assert moved.scan_binding != original.scan_binding and moved != original


def test_media_mirror_http_views_preserve_legacy_status_and_expose_configuration(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor = Actor(uuid4(), "admin", "Admin", "admin", {"settings:read": "all"})
    readiness: list[tuple[MirrorReadiness, str]] = [
        ("receiver_upgrade_required", "awaiting_receiver"),
        ("receiver_config_error", "awaiting_receiver"),
        ("ready", "ready"),
    ]
    queue: MediaMirrorNodeStatus = {
        "pending": 1,
        "failed": 0,
        "last_success_at": None,
        "errors": {},
    }
    state = MediaMirrorSettingsState(
        revision=3,
        source_epoch=uuid4(),
        sender_enabled=True,
        sender_available=True,
        delivery_enabled=False,
        sender_settings=MediaMirrorSenderSettings(
            uploads_path="data/uploads",
            request_timeout_seconds=15,
            max_attempts=5,
            batch_size=12,
        ),
        nodes=[
            MediaMirrorNode(
                node_id=f"web-{index}",
                receiver_enabled=True,
                policy_revision=2,
                build="fixture",
                readiness=current,
                scan_pending=True,
                queue=queue,
                connection="online",
                receiver_settings=MediaMirrorReceiverSettings(
                    receive_directory="archive/library", public_prefix="/files"
                ),
                paths_configurable=True,
            )
            for index, (current, _) in enumerate(readiness)
        ],
    )
    read_state = AsyncMock(return_value=state)
    monkeypatch.setattr(settings_router, "read_media_mirror", read_state)

    with _media_mirror_client(test_settings, actor) as client:
        legacy = client.get(MEDIA_MIRROR_PATH)
        configured = client.get(MEDIA_MIRROR_PATH, params={"view": "configuration"})
        for view in ("", "unknown"):
            rejected = client.get(MEDIA_MIRROR_PATH, params={"view": view})
            assert rejected.status_code == 422
    assert read_state.await_count == 2

    for response in (legacy, configured):
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "private, no-store"
        assert response.json()["success"] is True
    assert legacy.json()["data"] == {
        "revision": 3,
        "source_epoch": str(state.source_epoch),
        "sender_enabled": True,
        "sender_available": True,
        "delivery_enabled": False,
        "nodes": [
            {
                "node_id": f"web-{index}",
                "receiver_enabled": True,
                "policy_revision": 2,
                "build": "fixture",
                "readiness": old,
                "scan_pending": True,
                "queue": queue,
                "connection": "online",
            }
            for index, (_, old) in enumerate(readiness)
        ],
    }
    assert configured.json()["data"] == state.model_dump(mode="json")


def test_media_mirror_http_does_not_open_either_view_to_non_admin_sessions_or_keys(
    test_settings: Settings,
) -> None:
    actors = (
        Actor(uuid4(), "user", "User", "user", {"settings:read": "all"}),
        Actor(uuid4(), "admin", "Admin", "admin", {"settings:read": "all"}, "api_key"),
    )
    for actor in actors:
        with _media_mirror_client(test_settings, actor) as client:
            legacy = client.get(MEDIA_MIRROR_PATH)
            configured = client.get(MEDIA_MIRROR_PATH, params={"view": "configuration"})
            for response in (legacy, configured):
                assert response.status_code == 403
                assert response.json()["code"] == 40364
                assert "data" not in response.json()


def test_media_mirror_contract_keeps_legacy_operation_and_adds_configured_union() -> None:
    schema = build_schema()
    operations = {item["name"]: item for item in schema["x-everunfold-operations"]}
    legacy = operations["readMediaMirrorSettings"]
    configured = operations["readMediaMirrorConfiguration"]
    assert "input" not in legacy
    for operation in (legacy, configured):
        assert (operation["method"], operation["path"]) == ("GET", MEDIA_MIRROR_PATH)

    def resolve(field: dict[str, Any]) -> dict[str, Any]:
        ref: str = field["$ref"]
        definition: dict[str, Any] = schema["$defs"][ref.removeprefix("#/$defs/")]
        return definition

    query = resolve(schema["properties"][configured["input"]])
    assert query["required"] == ["view"]
    assert query["properties"]["view"]["const"] == "configuration"

    legacy_envelope = resolve(schema["properties"][legacy["response"]])
    legacy_status_ref = legacy_envelope["properties"]["data"]
    legacy_status = resolve(legacy_status_ref)
    legacy_node = resolve(legacy_status["properties"]["nodes"]["items"])
    assert legacy_status["additionalProperties"] is legacy_node["additionalProperties"] is False
    assert set(legacy_status["properties"]) == {
        "revision",
        "source_epoch",
        "sender_enabled",
        "sender_available",
        "delivery_enabled",
        "nodes",
    }
    assert set(legacy_node["properties"]) == {
        "node_id",
        "receiver_enabled",
        "policy_revision",
        "build",
        "scan_pending",
        "queue",
        "connection",
        "readiness",
    }
    assert set(legacy_node["properties"]["readiness"]["enum"]) == {
        "node_disabled",
        "unpaired",
        "credential_missing",
        "not_installed",
        "deployment_denied",
        "disabled",
        "awaiting_receiver",
        "ready",
    }

    configured_envelope = resolve(schema["properties"][configured["response"]])
    candidates = configured_envelope["properties"]["data"]["anyOf"]
    assert len(candidates) == 2 and legacy_status_ref in candidates
    full = resolve(next(candidate for candidate in candidates if candidate != legacy_status_ref))
    assert set(full["properties"]) == legacy_status["properties"].keys() | {"sender_settings"}
    node = resolve(full["properties"]["nodes"]["items"])
    assert set(node["properties"]) == legacy_node["properties"].keys() | {
        "receiver_settings",
        "paths_configurable",
    }
