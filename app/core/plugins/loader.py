"""Installed metadata and the contributions collected from active plugin code."""

import hashlib
import inspect
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping, Set
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

from fastapi import APIRouter

from app.core.jobs.definitions import TaskDefinition
from app.core.plugins.business_events import BusinessHandler
from app.core.plugins.definition import Plugin, PluginRuntime
from app.core.plugins.general_settings import GeneralSettings
from app.core.plugins.media_events import MediaEventHandler
from app.core.plugins.media_uploads import MediaUploadStep
from app.core.plugins.publication import PublicationStep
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
    info: BackendPluginInfo
    definition: Plugin = field(default_factory=Plugin)
    router: APIRouter = field(default_factory=APIRouter)
    routes: tuple[RouteContribution, ...] = ()
    tasks: tuple[TaskDefinition, ...] = ()
    shortcodes: tuple[ShortcodeItem, ...] = ()
    captcha: tuple[CaptchaProvider, ...] = ()
    notifications: tuple[NotificationPlatform, ...] = ()
    locales: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    publication: Mapping[str, PublicationStep] = field(default_factory=dict)
    cache_event_handler: CacheEventHandler | None = None
    notification_events: tuple[NotificationEventDefinition, ...] = ()
    business_handler: BusinessHandler | None = None
    media_event_handler: MediaEventHandler | None = None
    media_upload_steps: tuple[MediaUploadStep, ...] = ()
    general_settings: tuple[Callable[[GeneralSettings], None], ...] = ()
    resolver: Callable[[], "LoadedPlugin"] | None = None

    def resolve(self) -> "LoadedPlugin":
        return self.resolver() if self.resolver else self


@dataclass(frozen=True)
class PluginCatalog:
    plugins: tuple[LoadedPlugin, ...]
    invalid_packages: tuple[str, ...] = ()
    _source_folders: Mapping[str, Path] | None = field(default=None, compare=False, repr=False)

    def directory(self, plugin_id: str) -> Path | None:
        return self._source_folders.get(plugin_id) if self._source_folders else None

    def validate_registration(self) -> None:
        if self.invalid_packages:
            raise ValueError("Invalid backend plugin metadata: " + ", ".join(self.invalid_packages))
        owners: dict[tuple[str, str], str] = {}
        for item in self.plugins:
            _claim_contributions(owners, item, _location(item.info.id, self._source_folders))

    def snapshot(self) -> list[dict[str, Any]]:
        return [
            {
                "info": item.info.model_dump(mode="json"),
                "shortcodes": [code.model_dump(mode="json") for code in item.shortcodes],
                **(
                    {"publication": {phase: step.title for phase, step in item.publication.items()}}
                    if item.publication
                    else {}
                ),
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


@contextmanager
def build_context(location: str | None) -> Iterator[None]:
    """Attach the known package location to errors from trusted author code."""
    try:
        yield
    except Exception as error:
        if location is None:
            raise
        raise ValueError(f"{location}: {error}") from error


def _location(identity: str, folders: Mapping[str, Path] | None) -> str:
    folder = folders.get(identity) if folders else None
    return f"{identity} ({folder})" if folder else identity


def _claim_contributions(
    owners: dict[tuple[str, str], str], item: LoadedPlugin, location: str
) -> None:
    def claim(kind: str, identity: str) -> None:
        key = (kind, identity)
        if key in owners:
            raise ValueError(f"Duplicate {kind}: {identity} ({owners[key]} and {location})")
        owners[key] = location

    for task in item.tasks:
        claim("backend task", task.id)
    for code in item.shortcodes:
        claim("backend shortcode ID", code.id)
        claim("backend shortcode name", code.source.name)
    for provider in item.captcha:
        claim("CAPTCHA provider", provider.id)
    for platform in item.notifications:
        claim("notification platform", platform.id)
    for event in item.notification_events:
        claim("notification event", event.id)


def unresolved_requirements(
    pending: Iterable[tuple[str, Iterable[str]]], available: Set[str]
) -> str:
    return "; ".join(
        f"{owner} requires {', '.join(sorted(set(requires) - available))}"
        for owner, requires in sorted(pending)
    )


def register_plugin(plugin: Plugin, metadata: BackendPluginInfo) -> LoadedPlugin:
    """Run an activated entry point and retain its actual registrations for this process."""
    registry = PluginRegistry(metadata.id)
    try:
        result = cast(Callable[[PluginRegistry], object], plugin.setup)(registry)
        if result is not None:
            if inspect.iscoroutine(result):
                result.close()
            raise ValueError(f"Plugin setup must be synchronous: {metadata.id}")
    finally:
        registry.close()

    info = metadata.model_copy(deep=True)
    info.tasks = [item.id for item in registry.tasks.items]
    info.shortcodes = [item.source.name for item in registry.shortcodes._items]
    info.captcha_providers = [item.id for item in registry.captcha._items]
    info.notification_platforms = [item.id for item in registry.notifications.items]
    info.widgets = [item.widget for item in registry.captcha._items]
    return LoadedPlugin(
        info=info,
        definition=plugin,
        routes=tuple(registry.routes.items),
        router=registry.router,
        tasks=tuple(registry.tasks.items),
        shortcodes=tuple(registry.shortcodes._items),
        captcha=tuple(registry.captcha._items),
        notifications=tuple(registry.notifications.items),
        locales=MappingProxyType(
            {
                locale: MappingProxyType(messages.copy())
                for locale, messages in registry.locales._items.items()
            }
        ),
        publication=MappingProxyType(registry.publication.steps.copy()),
        cache_event_handler=registry.cache_events.handler,
        notification_events=tuple(registry.notifications.events),
        business_handler=registry.business_events.handler,
        media_event_handler=registry.media_events.handler,
        media_upload_steps=tuple(registry.media_uploads.items),
        general_settings=tuple(registry.general_settings.callbacks),
    )


def directory_digest(directory: Path) -> str:
    digest = hashlib.sha256()
    for file in sorted(directory.rglob("*")):
        relative = file.relative_to(directory)
        if relative.as_posix() == "plugin-index.json" or relative.parts[0] == "assets":
            continue
        if any(part.startswith(".") or part == "__pycache__" for part in relative.parts):
            continue
        if file.is_symlink():
            raise ValueError("Backend plugin resources must not be symlinks")
        if file.is_file():
            digest.update(relative.as_posix().encode() + b"\0")
            with file.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


def plugin_folders(root: Path, package: str) -> Iterable[Path]:
    folders = {entry.parent for entry in root.glob("*/plugin.py")}
    folders.update(index.parent for index in root.glob("*/plugin-index.json"))
    for folder in sorted(folders):
        # The operations monitor has an explicit API-only mount and config-owned enablement.
        if package == "app.plugins" and folder.name == "nodes_monitor":
            continue
        yield folder


@lru_cache(maxsize=1)
def plugin_catalog() -> PluginCatalog:
    from app.core.plugins.packages import read_packages

    return read_packages(Path(__file__).resolve().parents[2] / "plugins")
