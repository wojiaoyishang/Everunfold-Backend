"""Applied activation determines whether registered page capabilities are reachable."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.content.models import SiteSettings
from app.modules.settings.defaults import public_settings
from app.modules.settings.extensions_schemas import ExtensionInventory
from app.modules.settings.models import FrontendExtensionInventory, NodePolicy
from app.modules.settings.node_plugin_schemas import NodePluginPolicy
from app.modules.settings.node_registry import registry_directory, registry_record

FRONTEND_HISTORY = "_frontend_plugin_history"


def remember_contributions(
    data: dict[str, Any], node: str, inventories: list[ExtensionInventory]
) -> dict[str, Any]:
    """Retain identifiers for existing content when a node no longer reports a renderer."""
    history = data.get(FRONTEND_HISTORY, {})
    packages = dict(history.get(node, {}))
    for inventory in inventories:
        for plugin in inventory.plugins:
            old = packages.get(plugin.id, {})
            entry = {
                field: sorted(set(old.get(field, ())) | set(getattr(plugin, field)))
                for field in ("page_ids", "shortcodes", "components")
            }
            if any(entry.values()):
                packages[plugin.id] = entry
    if packages and packages != history.get(node):
        return {**data, FRONTEND_HISTORY: {**history, node: packages}}
    return data


async def node_page_activation(
    session: AsyncSession,
) -> tuple[dict[str, dict[str, bool]], set[str]]:
    site = await session.get(SiteSettings, 1)
    preferences = public_settings(site.data if site else {}).extensions
    policies = {
        p.node_id: NodePluginPolicy.model_validate(p.data["plugins"])
        for p in await session.scalars(select(NodePolicy))
        if p.data.get("plugins") is not None
    }
    nodes: dict[str, dict[str, bool]] = {
        node: {page: False for package in owners.values() for page in package.get("page_ids", ())}
        for node, owners in (site.data if site else {}).get(FRONTEND_HISTORY, {}).items()
    }
    for row in await session.scalars(select(FrontendExtensionInventory)):
        policy = policies.get(row.node_id)
        flags = nodes.setdefault(row.node_id, {})
        for plugin in ExtensionInventory.model_validate(row.data).plugins:
            active = plugin.id in policy.enabled if policy else preferences.enables(plugin.id)
            flags.update(dict.fromkeys(plugin.page_ids, active))
    return nodes, set(policies)


async def disabled_page_ids(
    session: AsyncSession, enabled_nodes: set[str] | None = None
) -> set[str]:
    nodes, _ = await node_page_activation(session)
    if enabled_nodes is None:
        registry = await registry_record(session)
        if registry:
            enabled_nodes = {
                node
                for node, target in registry_directory(registry).targets.items()
                if target.enabled
            }
    known = {page for flags in nodes.values() for page in flags}
    available = {
        page
        for node, flags in nodes.items()
        if enabled_nodes is None or node in enabled_nodes
        for page, active in flags.items()
        if active
    }
    return known - available
