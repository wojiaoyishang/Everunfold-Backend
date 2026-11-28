"""The management contract distinguishes desired flags, service permissions and proven workers."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.modules.auth.service import AuthFailure
from app.modules.settings.extensions_schemas import ExtensionInventory, FrontendPluginInfo
from app.modules.settings.node_plugin_schemas import (
    NodePluginForm,
    NodePluginPolicy,
    PluginManagementReport,
)
from app.modules.settings.node_plugins import adopt_node, checked_options
from app.modules.settings.schemas import CachePolicy


def package(identity, **metadata):
    return {"id": identity, "title": identity, "build": "a" * 64, **metadata}


def inventory(plugins, **kwargs):
    return ExtensionInventory.model_validate(
        {"pages": {"protocol": "pages-1", "pages": []}, "plugins": plugins, **kwargs}
    )


def test_upgrade_and_uninstall_preserve_activation_boundaries():
    asyncio.run(upgrade_and_uninstall())


async def upgrade_and_uninstall():
    epoch = uuid4()
    allowed = "test.receiver"
    ui = "test.editor"
    extra = "test.new"
    items = [package(allowed, server_entry=True), package(ui), package(extra)]
    report = {"source_epoch": epoch, "server_allowed": [allowed], "expected_workers": 2}
    incoming = inventory(items, management=report)
    previous = SimpleNamespace(data=inventory(items[:2]).model_dump(mode="json"))
    site = SimpleNamespace(
        source_epoch=epoch, data={"extensions": {"enabled_plugins": [ui, extra]}}
    )
    current = SimpleNamespace(value=CachePolicy(media_mirror_public_prefix="/files"), revision=7)
    service = SimpleNamespace(
        site=AsyncMock(return_value=site),
        policy=AsyncMock(return_value=current),
        stage_policy=AsyncMock(),
    )
    await adopt_node(service, "node-b", incoming, previous)
    saved = service.stage_policy.await_args.args[1]
    assert saved.expected_revision == 7
    assert saved.value.plugins == NodePluginPolicy(
        enabled=[ui], services=[allowed], options={"core.media-mirror": {"public_prefix": "/files"}}
    )
    service.stage_policy.reset_mock()
    await adopt_node(service, "node-a", incoming, None)
    fresh = service.stage_policy.await_args.args[1].value.plugins
    assert fresh.enabled == fresh.services == []
    current.value = saved.value
    current.value.plugins.options[ui] = {"title": "Saved presentation"}
    await adopt_node(service, "node-b", inventory([items[0]], management=report), previous)
    removed = service.stage_policy.await_args.args[1].value.plugins
    assert removed.enabled == [] and removed.services == [allowed]
    assert removed.options[ui] == {"title": "Saved presentation"}
    with pytest.raises(AuthFailure):
        await adopt_node(
            service,
            "node-b",
            inventory(items, management={**report, "source_epoch": uuid4()}),
            previous,
        )


def test_form_values_are_typed_and_only_accept_declared_fields():
    form = NodePluginForm.model_validate(
        {
            "fields": [
                {"key": "enabled", "label": "Show", "kind": "switch"},
                {"key": "color", "label": "Color", "kind": "color", "public": True},
                {
                    "key": "position",
                    "label": "Position",
                    "kind": "select",
                    "choices": ["top", "bottom"],
                },
            ]
        }
    )
    plugin = FrontendPluginInfo.model_validate(package("test.settings", management=form))
    assert not form.fields[0].public
    for invalid in (
        {"unknown": "anything"},
        {"enabled": "false"},
        {"position": "side"},
        {"color": "current"},
    ):
        with pytest.raises(AuthFailure):
            checked_options(plugin, invalid)
    assert (
        checked_options(plugin, {"enabled": False, "position": "top", "color": "#ffffff"})[
            "enabled"
        ]
        is False
    )
    cdn = FrontendPluginInfo.model_validate(
        package("core.cdn", management={"fields": [{"key": "css", "label": "CSS", "kind": "url"}]})
    )
    assert checked_options(cdn, {"css": "https://assets.example/css/"}) == {
        "css": "https://assets.example/css"
    }
    with pytest.raises(ValidationError):
        NodePluginForm.model_validate({"fields": [form.fields[0], form.fields[0]]})


def test_receipts_cannot_count_more_processes_than_the_node_has():
    with pytest.raises(ValidationError):
        PluginManagementReport.model_validate(
            {
                "source_epoch": uuid4(),
                "expected_workers": 1,
                "server_allowed": [],
                "workers": [{"count": 2, "revision": 1, "enabled": [], "services": []}],
            }
        )


def test_other_settings_readers_cannot_read_private_node_options(monkeypatch):
    import json

    from app.modules.settings import extensions_router
    from app.modules.settings.extensions_schemas import ExtensionCatalog

    node = {
        "node_id": "node-b",
        "enabled": True,
        "reported_at": None,
        "inventory": None,
        "policy": {
            "enabled": ["test.receiver"],
            "options": {"test.receiver": {"note": "operator setting"}},
        },
    }

    def catalog(*args):
        return ExtensionCatalog.model_validate({"nodes": [node]})

    monkeypatch.setattr(extensions_router, "catalog", AsyncMock(side_effect=catalog))
    for method, role, visible in [
        ("session", "admin", True),
        ("session", "editor", False),
        ("api_key", "admin", False),
    ]:
        ctx = SimpleNamespace(
            service=SimpleNamespace(session=None, config=None),
            actor=SimpleNamespace(auth_method=method, role=role),
        )
        result = asyncio.run(extensions_router.read_extensions(ctx))
        policy = json.loads(result.body)["data"]["nodes"][0]["policy"]
        assert policy["enabled"] == ["test.receiver"]
        assert bool(policy["options"]) == visible
