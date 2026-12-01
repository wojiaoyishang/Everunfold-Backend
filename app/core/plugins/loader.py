"""Only app/plugins/*/plugin.py is discovered; other files belong to the author."""

import hashlib
import importlib
import inspect
import json
import re
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

from fastapi import APIRouter

from app.core.jobs.definitions import TaskDefinition
from app.core.plugins.artwork import PluginArtwork, read_artwork
from app.core.plugins.business_events import BusinessHandler
from app.core.plugins.definition import Plugin, PluginRuntime
from app.core.plugins.general_settings import GeneralSettings
from app.core.plugins.media_events import MediaEventHandler
from app.core.plugins.media_uploads import MediaUploadStep
from app.core.plugins.registry import PluginRegistry
from app.core.plugins.routes import RouteContribution
from app.modules.captcha.providers import CaptchaProvider
from app.modules.notifications.definitions import NotificationEventDefinition
from app.modules.notifications.platforms import NotificationPlatform
from app.modules.settings.cache_event_schema import CacheEventHandler
from app.modules.settings.extensions_schemas import BackendPluginInfo
from app.modules.shortcodes.schemas import ShortcodeItem


@dataclass(frozen=True)
class LoadedPlugin:
    routes: tuple[RouteContribution, ...]
    router: APIRouter
    tasks: tuple[TaskDefinition, ...]
    definition: Plugin
    info: BackendPluginInfo
    shortcodes: tuple[ShortcodeItem, ...]
    captcha: tuple[CaptchaProvider, ...]
    notifications: tuple[NotificationPlatform, ...]
    locales: Mapping[str, Mapping[str, str]]
    cache_event_handler: CacheEventHandler | None = None
    notification_events: tuple[NotificationEventDefinition, ...] = ()
    artwork: PluginArtwork | None = None
    business_handler: BusinessHandler | None = None
    media_event_handler: MediaEventHandler | None = None
    media_upload_steps: tuple[MediaUploadStep, ...] = ()
    general_settings: tuple[Callable[[GeneralSettings], None], ...] = ()
    runtime_manifest: dict[str, Any] | None = None
    resolver: Callable[[], "LoadedPlugin"] | None = None

    def resolve(self) -> "LoadedPlugin":
        return self.resolver() if self.resolver else self


@dataclass(frozen=True)
class PluginCatalog:
    plugins: tuple[LoadedPlugin, ...]
    invalid_packages: tuple[str, ...] = ()

    def snapshot(self) -> list[dict[str, Any]]:
        return [
            {
                "info": item.info.model_dump(mode="json"),
                "shortcodes": [code.model_dump(mode="json") for code in item.shortcodes],
                **({"cache_events": "cache-event-1"} if item.cache_event_handler else {}),
            }
            for item in self.plugins
        ]

    def provider_owner(self, identity: str) -> str | None:
        return next(
            (
                item.info.id
                for item in self.plugins
                if any(provider.id == identity for provider in item.captcha)
            ),
            None,
        )

    def notification_platform(self, identity: str) -> NotificationPlatform | None:
        return next(
            (
                platform
                for item in self.plugins
                for platform in item.notifications
                if platform.id == identity
            ),
            None,
        )

    @asynccontextmanager
    async def lifespan(self, context: PluginRuntime) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            for item in self.plugins:
                stack.push_async_callback(item.definition.shutdown, context)
                await item.definition.startup(context)
            yield


def collect_plugins(
    entries: Iterable[tuple[Plugin, str]],
    *,
    artwork: Mapping[str, PluginArtwork] | None = None,
    resolved_dependencies: Iterable[str] = (),
) -> PluginCatalog:
    previews = artwork or {}
    satisfied = set(resolved_dependencies)
    pending: dict[str, tuple[Plugin, BackendPluginInfo]] = {}
    for plugin, digest in entries:
        if not isinstance(plugin, Plugin) or plugin.api_version != 1:
            raise ValueError("Unsupported backend plugin interface")
        preview = previews.get(plugin.id)
        info = BackendPluginInfo(
            id=plugin.id,
            title=plugin.title,
            version=plugin.version,
            description=plugin.description,
            author=plugin.author,
            homepage=plugin.homepage,
            license=plugin.license,
            preview=f"/v1/extensions/artwork/{plugin.id}/{preview.filename}"
            if preview
            else plugin.preview,
            readme=plugin.readme,
            requires=list(plugin.requires),
            build=digest,
        )
        if info.id in pending:
            raise ValueError(f"Duplicate backend plugin: {info.id}")
        pending[info.id] = plugin, info
    completed: list[LoadedPlugin] = []
    ids: set[str] = set()
    names: set[str] = set()
    providers: set[str] = set()
    notification_platforms: set[str] = set()
    notification_events: set[str] = set()
    while pending:
        ready = sorted(key for key, (_, info) in pending.items() if set(info.requires) <= satisfied)
        if not ready:
            raise ValueError(
                "Missing or cyclic backend plugin dependencies: " + ", ".join(sorted(pending))
            )
        for key in ready:
            plugin, info = pending.pop(key)
            satisfied.add(key)
            registry = PluginRegistry(key)
            try:
                result = cast(Callable[[PluginRegistry], object], plugin.setup)(registry)
                if result is not None:
                    if inspect.iscoroutine(result):
                        result.close()
                    raise ValueError(f"Plugin setup must be synchronous: {key}")
            finally:
                registry.close()
            for code in registry.shortcodes._items:
                if code.id in ids or code.source.name in names:
                    raise ValueError(f"Duplicate backend shortcode: {code.source.name}")
                ids.add(code.id)
                names.add(code.source.name)
            for provider in registry.captcha._items:
                if provider.id in providers:
                    raise ValueError(f"Duplicate CAPTCHA provider: {provider.id}")
                providers.add(provider.id)
            for platform in registry.notifications.items:
                if platform.id in notification_platforms:
                    raise ValueError(f"Duplicate notification platform: {platform.id}")
                notification_platforms.add(platform.id)
            for event in registry.notifications.events:
                if event.id in notification_events:
                    raise ValueError(f"Duplicate notification event: {event.id}")
                notification_events.add(event.id)
            info.tasks = [item.id for item in registry.tasks.items]
            info.shortcodes = [item.source.name for item in registry.shortcodes._items]
            info.captcha_providers = [item.id for item in registry.captcha._items]
            info.notification_platforms = [item.id for item in registry.notifications.items]
            # Widget names are references to frontend contributions, not backend UI ownership.
            info.widgets = [item.widget for item in registry.captcha._items]
            fingerprint: dict[str, Any] = {
                "source": info.build,
                "info": info.model_dump(mode="json"),
                "shortcodes": [item.model_dump(mode="json") for item in registry.shortcodes._items],
                "locales": registry.locales._items,
                "notification_platforms": [
                    {
                        "id": item.id,
                        "title": item.title,
                        "description": item.description,
                        "kind": item.kind,
                        "delivery_semantics": item.delivery_semantics,
                    }
                    for item in registry.notifications.items
                ],
            }
            if registry.routes.items:
                fingerprint["routes"] = [item.manifest() for item in registry.routes.items]
            if registry.general_settings.callbacks:
                fingerprint["general_settings"] = 1
            if registry.cache_events.handler is not None:
                fingerprint["cache_events"] = "cache-event-1"
            if registry.business_events.handler is not None:
                fingerprint["business_events"] = "business-event-1"
            if registry.media_events.handler is not None:
                fingerprint["media_events"] = "media-event-1"
            if registry.media_uploads.items:
                fingerprint["media_uploads"] = [
                    {
                        "id": step.id,
                        "order": step.order,
                        "label": step.label,
                        "failure_policy": "configured"
                        if callable(step.failure_policy)
                        else step.failure_policy,
                        "timeout_seconds": step.timeout_seconds,
                    }
                    for step in registry.media_uploads.items
                ]
            if registry.notifications.events:
                fingerprint["notification_events"] = [
                    asdict(event) for event in registry.notifications.events
                ]
            info.build = hashlib.sha256(
                json.dumps(fingerprint, sort_keys=True).encode()
            ).hexdigest()
            completed.append(
                LoadedPlugin(
                    tuple(registry.routes.items),
                    registry.router,
                    tuple(registry.tasks.items),
                    plugin,
                    info,
                    tuple(registry.shortcodes._items),
                    tuple(registry.captcha._items),
                    tuple(registry.notifications.items),
                    MappingProxyType(
                        {
                            locale: MappingProxyType(messages.copy())
                            for locale, messages in registry.locales._items.items()
                        }
                    ),
                    cache_event_handler=registry.cache_events.handler,
                    notification_events=tuple(registry.notifications.events),
                    artwork=previews.get(key),
                    business_handler=registry.business_events.handler,
                    media_event_handler=registry.media_events.handler,
                    media_upload_steps=tuple(registry.media_uploads.items),
                    general_settings=tuple(registry.general_settings.callbacks),
                )
            )
    return PluginCatalog(tuple(completed))


def directory_digest(directory: Path) -> str:
    digest = hashlib.sha256()
    for file in sorted(directory.rglob("*")):
        relative = file.relative_to(directory)
        if relative.as_posix() == "plugin-index.json":
            continue
        if any(part.startswith(".") or part == "__pycache__" for part in relative.parts):
            continue
        if file.is_symlink():
            raise ValueError("Backend plugin resources must not be symlinks")
        if file.is_file():
            digest.update(relative.as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(file.read_bytes()).digest())
    return digest.hexdigest()


def plugin_folders(root: Path, package: str) -> Iterable[Path]:
    for entry in sorted(root.glob("*/plugin.py")):
        # The operations monitor has an explicit API-only mount and config-owned enablement.
        if package == "app.plugins" and entry.parent.name == "nodes_monitor":
            continue
        if (
            not re.fullmatch(r"[a-z][a-z0-9_]*", entry.parent.name)
            or entry.is_symlink()
            or entry.parent.is_symlink()
        ):
            raise ValueError("Invalid backend plugin directory")
        yield entry.parent


def discover_plugins(root: Path, package: str = "app.plugins") -> PluginCatalog:
    """Compile SDK declarations in the trusted, offline package builder only."""
    entries: list[tuple[Plugin, str]] = []
    artwork: dict[str, PluginArtwork] = {}
    for folder in plugin_folders(root, package):
        module = importlib.import_module(f"{package}.{folder.name}.plugin")
        plugin = getattr(module, "plugin", None)
        if not isinstance(plugin, Plugin):
            raise ValueError(f"Entry must export a Plugin object: {folder.name}")
        entries.append((plugin, directory_digest(folder)))
        if plugin.preview.startswith("asset:"):
            artwork[plugin.id] = read_artwork(folder, plugin.preview)
    return collect_plugins(entries, artwork=artwork)


@lru_cache(maxsize=1)
def plugin_catalog() -> PluginCatalog:
    from app.core.plugins.packages import read_packages

    return read_packages(Path(__file__).resolve().parents[2] / "plugins")
