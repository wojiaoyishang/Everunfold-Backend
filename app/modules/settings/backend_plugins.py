"""Explicit, idempotent deployment of backend contributions into the reliable settings stream."""

import logging
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.plugins.loader import PluginCatalog, plugin_catalog
from app.core.plugins.state import CATALOG_KEY, installed_info
from app.modules.auth.service import AuthFailure
from app.modules.media.locking import lock_references
from app.modules.settings.cache_event_schema import CacheChange
from app.modules.settings.cache_events import stage_cache_events
from app.modules.settings.defaults import public_settings
from app.modules.settings.extensions_schemas import ExtensionInventory, ExtensionPreferences
from app.modules.settings.models import FrontendExtensionInventory, SettingsAudit
from app.modules.settings.node_registry import read_targets
from app.modules.settings.service import SettingsService

logger = logging.getLogger(__name__)

_REMOVED_LEGACY_PLUGINS = "_removed_legacy_backend_plugins"


def validate_names(catalog: PluginCatalog, inventory: ExtensionInventory) -> None:
    reserved = {name for plugin in catalog.plugins for name in plugin.info.shortcodes}
    names: set[str] = set()
    for plugin in inventory.plugins:
        for name in plugin.shortcodes:
            if name in reserved or name in names or name.startswith("custom:"):
                raise AuthFailure(422, 42298, "插件短代码名称与已登记的定义冲突")
            names.add(name)


def _prepare_activation(
    data: dict[str, Any], previous: set[str], current: set[str]
) -> ExtensionPreferences:
    preferences = ExtensionPreferences.model_validate(data.get("extensions", {}))
    if preferences.enabled_plugins is not None:
        return preferences

    # Keep legacy choices on reinstall: the old blacklist treats absence as enabled.
    removed = set(data.get(_REMOVED_LEGACY_PLUGINS, ()))
    disabled = set(preferences.disabled_plugins)
    first_install = current - previous - removed - disabled
    if first_install:
        preferences = ExtensionPreferences.model_validate(
            {**preferences.model_dump(), "disabled_plugins": sorted(disabled | first_install)}
        )
        data["extensions"] = preferences.model_dump(mode="json")
    removed = (removed | previous) - current
    if removed:
        data[_REMOVED_LEGACY_PLUGINS] = sorted(removed)
    else:
        data.pop(_REMOVED_LEGACY_PLUGINS, None)
    return preferences


async def install_backend_plugins(
    session: AsyncSession,
    config: Settings,
    *,
    commit: bool = True,
    keep_catalog_on_plugin_error: bool = False,
) -> bool:
    try:
        catalog = plugin_catalog()
        catalog.validate_registration()
    except ValueError as error:
        if not keep_catalog_on_plugin_error:
            raise
        logger.warning("Keeping existing backend plugin catalog: %s", error)
        return False
    await lock_references(session)
    service = SettingsService(session, config)
    site = await service.site(locked=True)
    snapshot = catalog.snapshot()
    if site.data.get(CATALOG_KEY) == snapshot:
        return False
    before = {item.id: item.build for item in installed_info(site.data)}
    after = {plugin.info.id: plugin.info.build for plugin in catalog.plugins}
    data = {**site.data, CATALOG_KEY: snapshot}
    try:
        for row in await session.scalars(select(FrontendExtensionInventory)):
            validate_names(catalog, ExtensionInventory.model_validate(row.data))
        preferences = _prepare_activation(data, set(before), set(after))
        for plugin in catalog.plugins:
            if preferences.enables(plugin.info.id) and any(
                not preferences.enables(dependency) for dependency in plugin.info.requires
            ):
                raise AuthFailure(422, 42298, "请同时启用依赖插件，或先停用依赖它的插件")
    except AuthFailure as error:
        if not keep_catalog_on_plugin_error:
            raise
        logger.warning("Keeping existing backend plugin catalog: %s", error.message)
        return False
    value = await service.resolve(public_settings(data))
    site.data = data
    site.generation += 1
    await stage_cache_events(
        session, site, "public-settings", site.generation, (CacheChange("settings_changed"),)
    )
    session.add(
        SettingsAudit(
            user_id=UUID(int=0),
            resource="backend-plugins",
            revision=site.generation,
            changes={"before": before, "after": after},
        )
    )
    for node, target in (await read_targets(session, config)).items():
        if target.enabled and target.settings_receiver_url:
            await service.enqueue(
                node, site.source_epoch, "public-settings", site.generation, value
            )
    if commit:
        await session.commit()
    return True
