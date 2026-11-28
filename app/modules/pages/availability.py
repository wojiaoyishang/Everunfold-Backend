"""Applied activation determines whether registered page capabilities are reachable."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.content.models import SiteSettings
from app.modules.settings.defaults import public_settings
from app.modules.settings.extensions_schemas import ExtensionInventory
from app.modules.settings.models import FrontendExtensionInventory, NodePolicy
from app.modules.settings.node_plugin_schemas import NodePluginPolicy


async def disabled_page_ids(session: AsyncSession) -> set[str]:
    site = await session.get(SiteSettings, 1)
    preferences = public_settings(site.data if site else {}).extensions
    policies = {
        p.node_id: NodePluginPolicy.model_validate(p.data["plugins"])
        for p in await session.scalars(select(NodePolicy))
        if p.data.get("plugins") is not None
    }
    known: set[str] = set()
    available: set[str] = set()
    for row in await session.scalars(select(FrontendExtensionInventory)):
        policy = policies.get(row.node_id)
        for plugin in ExtensionInventory.model_validate(row.data).plugins:
            known.update(plugin.page_ids)
            if plugin.id in policy.enabled if policy else preferences.enables(plugin.id):
                available.update(plugin.page_ids)
    return known - available
