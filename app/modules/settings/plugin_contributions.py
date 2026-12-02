"""Report executable backend contributions and routes confirmed by the selected nodes' workers."""

from typing import Any
from uuid import UUID

from fastapi.routing import iter_route_contexts
from sqlalchemy import select

from app.core.plugins.loader import PluginCatalog, plugin_catalog
from app.core.plugins.state import plugin_availability
from app.modules.settings.extensions_schemas import (
    ActivePluginContributions,
    BackendContributionCounts,
    ExtensionInventory,
)
from app.modules.settings.models import FrontendExtensionInventory, NodePolicy
from app.modules.settings.node_plugin_schemas import NodePluginPolicy
from app.modules.settings.node_registry import read_targets
from app.modules.settings.service import SettingsService


def backend_contributions(
    data: dict[str, Any], catalog: PluginCatalog
) -> dict[str, BackendContributionCounts]:
    result = {}
    for identity, plugin in plugin_availability(data, catalog).ready.items():
        manifest = plugin.runtime_manifest
        if manifest is not None:
            routes = len(manifest["routes"]) + len(manifest["native_routes"])
        else:
            routes = sum(len(group.routes) for group in plugin.routes) + sum(
                1 for _ in iter_route_contexts(plugin.router.routes)
            )
        result[identity] = BackendContributionCounts(
            routes=routes, shortcodes=len(plugin.shortcodes)
        )
    return result


def confirmed_route_counts(
    inventory: ExtensionInventory, policy: NodePluginPolicy, revision: int, epoch: UUID
) -> dict[str, int]:
    report = inventory.management
    if not report or report.source_epoch != epoch:
        return {}
    workers = report.workers
    if sum(w.count for w in workers) != report.expected_workers or any(
        w.error or w.revision != revision for w in workers
    ):
        return {}
    services = set(policy.enabled) & set(policy.services) & set(report.server_allowed)
    counts = {}
    for plugin in inventory.plugins:
        key = plugin.id
        if not plugin.server_entry or key not in services:
            continue
        if any(
            key not in w.enabled or key not in w.services or w.builds.get(key) != plugin.build
            for w in workers
        ):
            continue
        values = {(w.route_counts or {}).get(key) for w in workers}
        if len(values) == 1:
            count = values.pop()
            if count is not None:
                counts[key] = count
    return counts


async def active_contributions(service: SettingsService) -> ActivePluginContributions:
    site = await service.site()
    targets = await read_targets(service.session, service.config)
    enabled = [node for node, target in targets.items() if target.enabled]
    rows = await service.session.execute(
        select(FrontendExtensionInventory, NodePolicy)
        .join(NodePolicy, NodePolicy.node_id == FrontendExtensionInventory.node_id)
        .where(NodePolicy.node_id.in_(enabled))
    )
    frontend_routes = {}
    for inventory, policy in rows:
        if policy.data.get("plugins") is not None:
            frontend_routes[policy.node_id] = confirmed_route_counts(
                ExtensionInventory.model_validate(inventory.data),
                NodePluginPolicy.model_validate(policy.data["plugins"]),
                policy.revision,
                site.source_epoch,
            )
    return ActivePluginContributions(
        backend=backend_contributions(site.data, plugin_catalog()), frontend_routes=frontend_routes
    )
