"""The workspace reflects the receiver's actual workers, independent of other nodes."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from starlette.requests import Request

from app.core.plugins.frontend_identity import authenticated_frontend
from app.modules.auth.service import AuthFailure
from app.modules.settings import extensions_router, node_plugins
from app.modules.settings.extensions_schemas import ExtensionInventory
from app.modules.settings.node_plugin_schemas import NodePluginPolicy
from app.modules.settings.schemas import NodeSiteOverrides


def test_workspace_requires_same_epoch_revision_all_workers_and_exact_build(monkeypatch):
    epoch = uuid4()
    build = "a" * 64
    identity = "sample.toolbox"
    fields = [
        {"key": "secret", "label": "Secret"},
        {"key": "tone", "label": "Tone", "public": True},
        {"key": "extra", "label": "Extra", "public": True, "requires_plugin": "sample.other"},
    ]
    inventory = ExtensionInventory.model_validate(
        {
            "pages": {"pages": []},
            "plugins": [
                {
                    "id": identity,
                    "title": "Tools",
                    "build": build,
                    "management": {"fields": fields},
                    "workspace": {
                        "pages": [
                            {"id": "settings", "label": "Tools", "permission": "settings:read"}
                        ]
                    },
                }
            ],
            "management": {
                "source_epoch": epoch,
                "server_allowed": [],
                "expected_workers": 2,
                "workers": [
                    {
                        "count": 2,
                        "revision": 7,
                        "enabled": [identity],
                        "services": [],
                        "builds": {identity: build},
                    }
                ],
            },
        }
    )
    row = SimpleNamespace(data=inventory.model_dump(mode="json"), reported_at=None)
    service = SimpleNamespace(
        config=None,
        site=AsyncMock(return_value=SimpleNamespace(source_epoch=epoch, data={})),
        session=SimpleNamespace(get=AsyncMock(return_value=row)),
        policy=AsyncMock(
            return_value=SimpleNamespace(
                revision=7,
                value=SimpleNamespace(
                    plugins=NodePluginPolicy(
                        enabled=[identity],
                        options={
                            identity: {"secret": "private", "tone": "blue", "extra": "hidden"}
                        },
                    )
                ),
            )
        ),
    )
    monkeypatch.setattr(
        node_plugins,
        "read_targets",
        AsyncMock(return_value={"node-b": SimpleNamespace(enabled=True)}),
    )

    def view():
        return asyncio.run(node_plugins.read_workspace(service, "node-b"))

    reference = view()
    assert reference.status == "ready"
    assert reference.node_id == "node-b"
    assert reference.plugins[0].options == {"tone": "blue"}
    assert reference.plugins[0].workspace.pages[0].id == "settings"
    for key, value in [
        ("revision", 6),
        ("count", 1),
        ("builds", {identity: "b" * 64}),
        ("error", "reload_failed"),
    ]:
        row.data = inventory.model_dump(mode="json")
        row.data["management"]["workers"][0][key] = value
        pending = view()
        assert pending.status == "pending" and not pending.plugins
    row.data = inventory.model_dump(mode="json")
    row.data["management"]["source_epoch"] = str(uuid4())
    assert view().status == "pending"
    service.session.get = AsyncMock(return_value=None)
    assert view().status == "unreported"
    monkeypatch.setattr(
        node_plugins,
        "read_targets",
        AsyncMock(return_value={"node-b": SimpleNamespace(enabled=False)}),
    )
    assert view().status == "disabled"
    with pytest.raises(AuthFailure):
        asyncio.run(node_plugins.read_workspace(service, "unknown"))


def test_origin_node_requires_its_own_token_and_actual_peer(monkeypatch):
    binding = SimpleNamespace(
        enabled=True, allowed_peer_ips=["127.0.0.1/32"], token=lambda *_: "a" * 40
    )
    monkeypatch.setattr(
        extensions_router, "read_targets", AsyncMock(return_value={"node-a": binding})
    )
    runtime = SimpleNamespace(settings=SimpleNamespace())

    def verify(node, token, peer):
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/v1/demo",
                "client": (peer, 2000),
                "headers": [
                    (b"x-everunfold-node-id", node.encode()),
                    (b"authorization", ("Bearer " + token).encode()),
                    (b"x-forwarded-for", b"127.0.0.1"),
                ],
            }
        )
        return asyncio.run(authenticated_frontend(runtime, None, request))

    assert verify("node-a", "a" * 40, "127.0.0.1") == "node-a"
    for args in [
        ("node-a", "b" * 40, "127.0.0.1"),
        ("node-a", "a" * 40, "192.0.2.1"),
        ("../node-a", "a" * 40, "127.0.0.1"),
    ]:
        with pytest.raises(AuthFailure):
            verify(*args)


def test_explicit_empty_override_and_inheritance_are_distinct():
    assert NodeSiteOverrides(author_tagline="").model_dump(exclude_none=True) == {
        "author_tagline": ""
    }
    assert NodeSiteOverrides(author_tagline=None).model_dump(exclude_none=True) == {}
    with pytest.raises(ValidationError):
        NodeSiteOverrides.model_validate({"name": "not a node setting"})
