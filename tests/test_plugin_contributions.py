import asyncio
import os
from pathlib import Path
from typing import Any, Never
from uuid import uuid4

import httpx2 as httpx
import pytest

from app.core.database import Database
from app.core.plugins.loader import PluginCatalog, plugin_catalog
from app.core.plugins.state import CATALOG_KEY, plugin_availability
from app.modules.settings.backend_plugins import install_backend_plugins
from app.modules.settings.extensions_schemas import ExtensionInventory
from app.modules.settings.extensions_service import catalog_inventory
from app.modules.settings.node_plugin_schemas import NodePluginPolicy
from app.modules.settings.plugin_contributions import confirmed_route_counts, contribution_counts
from tests.test_accounts import AccountsTest, headers
from tests.test_api_keys import create_key
from tests.test_auth_http_processes import free_port, uvicorn_process
from tests.test_page_comments import comments as contribution_fixture

contribution_database = contribution_fixture


def test_backend_counts_active_code_without_resolving_disabled_plugins() -> None:
    from dataclasses import replace

    def unexpected_import() -> Never:
        pytest.fail("counting must not resolve a disabled plugin")

    catalog = PluginCatalog(
        tuple(
            p
            if p.info.id in {"example.routes", "core.basic-shortcodes"}
            else replace(p, resolver=unexpected_import)
            for p in plugin_catalog().plugins
        )
    )
    data: dict[str, Any] = {
        CATALOG_KEY: catalog.snapshot(),
        "extensions": {"enabled_plugins": ["example.routes", "core.basic-shortcodes"]},
    }
    counts = contribution_counts(plugin_availability(data, catalog).ready.values())
    assert set(counts) == {"example.routes", "core.basic-shortcodes"}
    assert counts["example.routes"].routes == 7
    assert counts["core.basic-shortcodes"].shortcodes == 2
    outdated = next(p for p in data[CATALOG_KEY] if p["info"]["id"] == "example.routes")
    outdated["info"]["build"] = "0" * 64
    assert set(contribution_counts(plugin_availability(data, catalog).ready.values())) == {
        "core.basic-shortcodes"
    }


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
    changes: tuple[dict[str, object], ...] = (
        {"route_counts": None},
        {"route_counts": {identity: 2}},
        {"error": "reload_failed"},
        {"services": []},
        {"builds": {identity: "b" * 64}},
    )
    for change in changes:
        report.workers[1] = report.workers[0].model_copy(update=change)
        assert not confirmed_route_counts(inventory, policy, 3, epoch)
    report.workers = [report.workers[0]]
    assert not confirmed_route_counts(inventory, policy, 3, epoch)
    report.workers[0].route_counts = {identity: 0}
    report.workers[0].count = 2
    assert confirmed_route_counts(inventory, policy, 3, epoch) == {identity: 0}
    public = catalog_inventory(encoded)
    assert public.management and "route_counts" not in public.management.workers[0].model_dump()


def test_contributions_require_settings_read_and_follow_plugin_activation(
    contribution_database: AccountsTest, tmp_path: Path
) -> None:
    ctx = contribution_database
    identity = "example.routes"
    catalog_path = "/v1/admin/extensions"
    counts_path = catalog_path + "/active-contributions"

    async def install() -> None:
        database = Database(ctx.settings.database.url.get_secret_value())
        try:
            async with database.session_factory() as session:
                await install_backend_plugins(session, ctx.settings)
        finally:
            await database.close()

    asyncio.run(install())
    limited, _ = create_key(ctx, permissions={"content:read": "all"})
    reader, _ = create_key(ctx, permissions={"settings:read": "all"})
    read_headers = {"Authorization": "Bearer " + reader["secret"]}
    env = {**os.environ, "CONFIG_FILE": str(tmp_path / "backend.local.toml")}
    env.pop("DATABASE_URL", None)
    env.pop("REDIS_URL", None)
    port = free_port()
    with (
        uvicorn_process(port, env),
        httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10, trust_env=False) as api,
    ):
        assert api.get(counts_path).status_code == 401
        denied = api.get(counts_path, headers={"Authorization": "Bearer " + limited["secret"]})
        assert denied.status_code == 403
        inventory = api.get(catalog_path, headers=read_headers)
        assert inventory.status_code == 200, inventory.text
        revision = inventory.json()["data"]["site_revision"]

        for enabled in (True, False):
            changed = ctx.root.patch(
                catalog_path + "/backend/" + identity,
                headers=headers(ctx.root),
                json={"enabled": enabled, "expected_revision": revision},
            )
            assert changed.status_code == 200, changed.text
            revision = changed.json()["data"]["site_revision"]
            counts = api.get(counts_path, headers=read_headers)
            assert counts.status_code == 200, counts.text
            assert counts.headers["Cache-Control"] == "private, no-store"
            backend = counts.json()["data"]["backend"]
            if enabled:
                assert backend[identity] == {"routes": 7, "shortcodes": 0}
            else:
                assert identity not in backend
            assert api.get(f"/v1/plugins/{identity}/hello").status_code == (200 if enabled else 404)

        installed = api.get(catalog_path, headers=read_headers)
        assert installed.status_code == 200, installed.text
        data = installed.json()["data"]
        assert identity in {item["id"] for item in data["backend_plugins"]}
        assert identity not in data["backend_enabled"]
