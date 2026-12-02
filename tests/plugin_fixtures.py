"""Assemble small runtime catalogs for tests without installing a filesystem package."""

from collections.abc import Awaitable, Callable, Iterable

from app.core.plugins.definition import Plugin, PluginRuntime, _FunctionPlugin
from app.core.plugins.loader import LoadedPlugin, PluginCatalog, register_plugin
from app.core.plugins.registry import PluginRegistry
from app.modules.settings.extensions_schemas import BackendPluginInfo


class FixtureEntry(Plugin):
    id: str
    title: str
    requires: tuple[str, ...] = ()


class FixturePlugin(_FunctionPlugin, FixtureEntry):
    pass


def define_plugin(
    *,
    id: str,
    title: str,
    setup: Callable[[PluginRegistry], None],
    requires: tuple[str, ...] = (),
    startup: Callable[[PluginRuntime], Awaitable[None]] | None = None,
    shutdown: Callable[[PluginRuntime], Awaitable[None]] | None = None,
) -> FixturePlugin:
    plugin = FixturePlugin(setup, startup, shutdown)
    plugin.id, plugin.title, plugin.requires = id, title, requires
    return plugin


def collect_plugins(entries: Iterable[tuple[FixtureEntry, str]]) -> PluginCatalog:
    pending: dict[str, tuple[Plugin, BackendPluginInfo]] = {}
    for plugin, build in entries:
        identity = plugin.id
        if identity in pending:
            raise ValueError(f"Duplicate backend plugin: {identity}")
        info = BackendPluginInfo(
            id=identity,
            title=plugin.title,
            version="1.0.0",
            build=build,
            requires=list(plugin.requires),
        )
        pending[info.id] = (plugin, info)
    ordered: dict[str, LoadedPlugin] = {}
    while pending:
        ready = sorted(
            key for key, (_, info) in pending.items() if set(info.requires) <= ordered.keys()
        )
        if not ready:
            raise ValueError("Missing or cyclic backend plugin dependencies")
        for key in ready:
            ordered[key] = register_plugin(*pending.pop(key))
    catalog = PluginCatalog(tuple(ordered.values()))
    catalog.validate_registration()
    return catalog
