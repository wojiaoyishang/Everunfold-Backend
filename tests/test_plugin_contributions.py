from uuid import uuid4

import pytest

from app.core.plugins.loader import PluginCatalog, plugin_catalog
from app.core.plugins.state import CATALOG_KEY
from app.modules.settings.extensions_schemas import ExtensionInventory
from app.modules.settings.extensions_service import catalog_inventory
from app.modules.settings.node_plugin_schemas import NodePluginPolicy
from app.modules.settings.plugin_contributions import backend_contributions, confirmed_route_counts


def test_backend_counts_only_executable_builds_without_resolving_code() -> None:
    from dataclasses import replace

    def unexpected_import():
        pytest.fail("counting a release must not resolve plugin code")

    catalog = PluginCatalog(
        tuple(replace(p, resolver=unexpected_import) for p in plugin_catalog().plugins)
    )
    data = {
        CATALOG_KEY: catalog.snapshot(),
        "extensions": {"enabled_plugins": ["example.routes", "core.basic-shortcodes"]},
    }
    counts = backend_contributions(data, catalog)
    assert set(counts) == {"example.routes", "core.basic-shortcodes"}
    assert counts["example.routes"].routes == 7
    assert counts["core.basic-shortcodes"].shortcodes == 2
    outdated = next(p for p in data[CATALOG_KEY] if p["info"]["id"] == "example.routes")
    outdated["info"]["build"] = "0" * 64
    assert set(backend_contributions(data, catalog)) == {"core.basic-shortcodes"}


def test_node_counts_require_matching_services_build_epoch_revision_and_all_workers() -> None:
    epoch, identity, build = uuid4(), "fixture.server", "a" * 64
    worker = {
        "revision": 3,
        "count": 1,
        "services": [identity],
        "enabled": [identity],
        "builds": {identity: build},
        "route_counts": {identity: 4},
    }
    encoded = {
        "plugins": [{"id": identity, "build": build, "title": "Server", "server_entry": True}],
        "pages": {"pages": []},
        "management": {
            "source_epoch": str(epoch),
            "expected_workers": 2,
            "server_allowed": [identity],
            "workers": [worker, worker],
        },
    }
    inventory = ExtensionInventory.model_validate(encoded)
    policy = NodePluginPolicy(services=[identity], enabled=[identity])
    assert confirmed_route_counts(inventory, policy, 3, epoch) == {identity: 4}
    assert not confirmed_route_counts(inventory, policy, 4, epoch)
    assert not confirmed_route_counts(inventory, policy, 3, uuid4())
    assert not confirmed_route_counts(inventory, NodePluginPolicy(enabled=[identity]), 3, epoch)
    assert not confirmed_route_counts(inventory, NodePluginPolicy(services=[identity]), 3, epoch)
    report = inventory.management
    assert report is not None
    for change in (
        {"route_counts": None},
        {"route_counts": {identity: 2}},
        {"error": "reload_failed"},
        {"services": []},
        {"builds": {identity: "b" * 64}},
    ):
        report.workers[1] = report.workers[0].model_copy(update=change)
        assert not confirmed_route_counts(inventory, policy, 3, epoch)
    report.workers = [report.workers[0]]
    assert not confirmed_route_counts(inventory, policy, 3, epoch)
    report.workers[0].route_counts = {identity: 0}
    report.workers[0].count = 2
    assert confirmed_route_counts(inventory, policy, 3, epoch) == {identity: 0}
    public = catalog_inventory(encoded)
    assert public.management and "route_counts" not in public.management.workers[0].model_dump()
