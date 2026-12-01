"""Persisted plugin declarations drive publication; Python objects never enter a snapshot."""

from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.modules.settings.extensions_schemas import BackendPluginInfo, ExtensionPreferences
from app.modules.shortcodes.registry import region_catalog
from app.modules.shortcodes.schemas import PublicShortcode, ShortcodeItem

if TYPE_CHECKING:
    from app.core.plugins.loader import LoadedPlugin, PluginCatalog


CATALOG_KEY = "_backend_plugins"


def installed_info(data: dict[str, Any]) -> list[BackendPluginInfo]:
    return [BackendPluginInfo.model_validate(item["info"]) for item in data.get(CATALOG_KEY, [])]


def enabled_ids(data: dict[str, Any], preferences: ExtensionPreferences | None = None) -> set[str]:
    return _configured_ids(
        installed_info(data),
        preferences or ExtensionPreferences.model_validate(data.get("extensions", {})),
    )


def _configured_ids(
    entries: Collection[BackendPluginInfo], preferences: ExtensionPreferences
) -> set[str]:
    enabled = {item.id for item in entries if preferences.enables(item.id)}
    while True:
        allowed = {
            item.id for item in entries if item.id in enabled and set(item.requires) <= enabled
        }
        if allowed == enabled:
            return allowed
        enabled = allowed


@dataclass(frozen=True)
class PluginAvailability:
    registered: dict[str, BackendPluginInfo]
    enabled: set[str]
    ready: dict[str, "LoadedPlugin"]


def plugin_availability(data: dict[str, Any], catalog: "PluginCatalog") -> PluginAvailability:
    """Distinguish the site's desired state from packages executable by this replica."""
    registered = {item.id: item for item in installed_info(data)}
    enabled = _configured_ids(
        registered.values(), ExtensionPreferences.model_validate(data.get("extensions", {}))
    )
    ready: dict[str, LoadedPlugin] = {}
    # Both package readers validate and order dependencies before their consumers.
    for plugin in catalog.plugins:
        info = plugin.info
        if (
            info.id in enabled
            and registered[info.id].build == info.build
            and all(dep in ready for dep in info.requires)
        ):
            ready[info.id] = plugin
    return PluginAvailability(registered, enabled, ready)


def shortcode_items(
    data: dict[str, Any], preferences: ExtensionPreferences | None = None
) -> list[ShortcodeItem]:
    active = enabled_ids(data, preferences)
    return [
        *region_catalog(),
        *(
            ShortcodeItem.model_validate(code)
            for item in data.get(CATALOG_KEY, [])
            if item["info"]["id"] in active
            for code in item["shortcodes"]
        ),
    ]


def cache_event_subscribers(data: dict[str, Any]) -> list[str]:
    active = enabled_ids(data)
    return [
        item["info"]["id"]
        for item in data.get(CATALOG_KEY, [])
        if item.get("cache_events") == "cache-event-1" and item["info"]["id"] in active
    ]


def public_shortcodes(
    data: dict[str, Any], preferences: ExtensionPreferences | None = None
) -> list[PublicShortcode]:
    return [item.compiled for item in shortcode_items(data, preferences)]


def provider_state(data: dict[str, Any], provider: str) -> tuple[bool, str]:
    if provider == "local":
        return True, "local"
    from app.core.plugins.loader import plugin_catalog

    catalog = plugin_catalog()
    owner = catalog.provider_owner(provider)
    state = plugin_availability(data, catalog)
    applied = state.registered.get(owner) if owner else None
    available = owner in state.ready if owner else False
    return available, f"{owner}:{applied.build if applied else 'unregistered'}:{available}"
