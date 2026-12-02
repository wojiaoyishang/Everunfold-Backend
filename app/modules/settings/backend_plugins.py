"""Explicit, idempotent deployment of backend contributions into the reliable settings stream."""

import logging
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.plugins.loader import PluginCatalog, plugin_catalog
from app.core.plugins.state import CATALOG_KEY, installed_info, plugin_availability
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


def project_registrations(
    data: dict[str, Any], catalog: PluginCatalog, *, install: bool = False
) -> set[str]:
    """Persist active declarations separately from IDs used for historical usage reports."""
    previous = {row["info"]["id"]: row for row in data.get(CATALOG_KEY, [])}
    if install:
        data[CATALOG_KEY] = catalog.snapshot()
    state = plugin_availability(data, catalog)
    snapshot = []
    for row in data.get(CATALOG_KEY, []):
        identity = row["info"]["id"]
        active = state.ready.get(identity)
        if not install and active is None and identity in state.enabled:
            # An older replica may disable one plugin during a rolling release.
            # Preserve the registered projection for other enabled builds it cannot run.
            snapshot.append(row)
            continue
        if active:
            item = PluginCatalog((active,)).snapshot()[0]
        else:
            info = state.registered[identity].model_copy(
                update={
                    key: []
                    for key in (
                        "shortcodes",
                        "tasks",
                        "widgets",
                        "captcha_providers",
                        "notification_platforms",
                        "page_ids",
                        "components",
                    )
                }
            )
            item = {"info": info.model_dump(mode="json"), "shortcodes": []}
        old = previous.get(identity, {})
        history = old.get("history", {})
        for key in ("shortcodes", "tasks", "captcha_providers", "widgets", "page_ids"):
            ids = set(history.get(key, ())) | set(old.get("info", {}).get(key, ()))
            ids.update(item["info"].get(key, ()))
            if ids:
                item.setdefault("history", {})[key] = sorted(ids)
        widgets = {
            **dict(
                zip(
                    old.get("info", {}).get("captcha_providers", []),
                    old.get("info", {}).get("widgets", []),
                    strict=False,
                )
            ),
            **history.get("captcha_widgets", {}),
        }
        if active:
            widgets.update({provider.id: provider.widget for provider in active.captcha})
        if widgets:
            item.setdefault("history", {})["captcha_widgets"] = widgets
        events = set(history.get("notification_events", ()))
        if active:
            events.update(event.id for event in active.notification_events)
        if events:
            item.setdefault("history", {})["notification_events"] = sorted(events)
        snapshot.append(item)
    data[CATALOG_KEY] = snapshot
    return set(state.ready)


async def project_activation(
    session: AsyncSession,
    data: dict[str, Any],
    before: ExtensionPreferences,
    after: ExtensionPreferences,
) -> dict[str, Any]:
    installed = {item.id for item in installed_info(data)}
    changed = before.changed_plugins(after) & installed
    if not changed:
        return data
    catalog = plugin_catalog()
    enabled = {identity for identity in installed if after.enables(identity)}
    projected = {**data, "extensions": after.model_dump(mode="json")}
    # Validate additions against the plugins that will stay enabled. A conflicting
    # addition must not displace a working registration earlier in sort order.
    added = changed & enabled
    if added:
        retained = {**data, "extensions": {"enabled_plugins": sorted(enabled - added)}}
        required = added | set(plugin_availability(retained, catalog).ready)
    else:
        required = set()
    ready = project_registrations(projected, catalog)
    if required - ready:
        raise AuthFailure(422, 42298, "后端插件启用失败，请检查依赖与注册日志")
    for row in await session.scalars(select(FrontendExtensionInventory)):
        validate_names(projected, ExtensionInventory.model_validate(row.data))
    return projected


def validate_names(data: dict[str, Any], inventory: ExtensionInventory) -> None:
    reserved = {name for plugin in installed_info(data) for name in plugin.shortcodes}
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
    before = {item.id: item.build for item in installed_info(site.data)}
    after = {plugin.info.id: plugin.info.build for plugin in catalog.plugins}
    data = dict(site.data)
    try:
        preferences = _prepare_activation(data, set(before), set(after))
        project_registrations(data, catalog, install=True)
        if data == site.data:
            return False
        for row in await session.scalars(select(FrontendExtensionInventory)):
            validate_names(data, ExtensionInventory.model_validate(row.data))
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
