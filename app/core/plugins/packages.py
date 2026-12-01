"""Read release metadata without importing plugin packages. Resolve code on invocation."""

import importlib
import json
import logging
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from typing import Any

from fastapi import APIRouter

from app.core.jobs.definitions import TaskDefinition
from app.core.plugins.artwork import read_artwork
from app.core.plugins.definition import Plugin
from app.core.plugins.loader import (
    LoadedPlugin,
    PluginCatalog,
    collect_plugins,
    directory_digest,
    plugin_folders,
    unresolved_requirements,
)
from app.core.plugins.media_uploads import MediaUploadStep
from app.modules.captcha.providers import CaptchaProvider
from app.modules.notifications.definitions import NotificationEventDefinition
from app.modules.notifications.platforms import NotificationPlatform
from app.modules.settings.extensions_schemas import BackendPluginInfo
from app.modules.shortcodes.schemas import ShortcodeItem

logger = logging.getLogger(__name__)


def read_package(folder: Path, package: str) -> LoadedPlugin:
    index = folder / "plugin-index.json"
    if index.is_symlink() or not index.is_file():
        raise ValueError(f"Missing release index for {folder.name}")
    data = json.loads(index.read_text(encoding="utf-8"))
    if data["format"] != 1:
        raise ValueError(f"Stale release index for {folder.name}")
    info = BackendPluginInfo.model_validate(data["info"])
    if data["source"] != directory_digest(folder):
        raise ValueError(f"Stale release index for {info.id} ({folder})")
    preview = data["preview"]
    artwork = read_artwork(folder, preview) if preview.startswith("asset:") else None

    def load_code() -> LoadedPlugin:
        if directory_digest(folder) != data["source"]:
            raise ValueError(f"Plugin files changed after discovery: {info.id}")
        module = importlib.import_module(f"{package}.{folder.name}.plugin")
        plugin = module.plugin
        if not isinstance(plugin, Plugin) or plugin.id != info.id:
            raise ValueError(f"Plugin entry disagrees with its release index: {info.id}")
        result = collect_plugins(
            [(plugin, data["source"])],
            artwork={info.id: artwork} if artwork else {},
            resolved_dependencies=info.requires,
        ).plugins[0]
        if result.info != info:
            raise ValueError(f"Plugin declarations disagree with its release index: {info.id}")
        return result

    lock = Lock()
    loaded: LoadedPlugin | None = None

    def resolve() -> LoadedPlugin:
        nonlocal loaded
        with lock:
            if loaded is None:
                loaded = load_code()
            return loaded

    # Descriptions, schemas and inventory scans only touch plain data. Each callback is
    # reached through its normal activation/build guard in the owning subsystem.
    def callback(
        field: str, index: int | None = None, method: str | None = None
    ) -> Callable[..., Any]:
        def invoke(*args: Any, **kwargs: Any) -> Any:
            target = getattr(resolve(), field)
            if index is not None:
                target = target[index]
            if method is not None:
                target = getattr(target, method)
            return target(*args, **kwargs)

        return invoke

    def task(index: int, row: dict[str, Any]) -> TaskDefinition:
        values = dict(row)
        schema = values.pop("schema")
        return TaskDefinition(
            **values,
            packaged_schema=schema,
            load_parameters=(lambda: resolve().tasks[index].parameters) if schema else None,
        )

    def upload(index: int, row: dict[str, Any]) -> MediaUploadStep:
        fields = dict(row)
        if fields["failure_policy"] == "configured":
            fields["failure_policy"] = callback("media_upload_steps", index, "failure_policy")
        return MediaUploadStep(
            **fields,
            start=callback("media_upload_steps", index, "start"),
            check=callback("media_upload_steps", index, "check"),
            cleanup=callback("media_upload_steps", index, "cleanup"),
        )

    return LoadedPlugin(
        routes=(),
        router=APIRouter(),
        definition=Plugin(),
        info=info,
        artwork=artwork,
        shortcodes=tuple(ShortcodeItem.model_validate(code) for code in data["shortcodes"]),
        tasks=tuple(task(i, row) for i, row in enumerate(data["tasks"])),
        locales=data["locales"],
        captcha=tuple(
            CaptchaProvider(**p, verify=callback("captcha", i, "verify"))
            for i, p in enumerate(data["captcha"])
        ),
        notifications=tuple(
            NotificationPlatform(**p, deliver=callback("notifications", i, "deliver"))
            for i, p in enumerate(data["notifications"])
        ),
        notification_events=tuple(
            NotificationEventDefinition(
                **{
                    **e,
                    "variables": tuple(e["variables"]),
                    "platform_ids": tuple(e["platform_ids"]),
                }
            )
            for e in data["notification_events"]
        ),
        media_event_handler=callback("media_event_handler") if data["media_events"] else None,
        cache_event_handler=callback("cache_event_handler") if data["cache_events"] else None,
        business_handler=callback("business_handler") if data["business_events"] else None,
        general_settings=tuple(
            callback("general_settings", i) for i in range(data["general_settings"])
        ),
        media_upload_steps=tuple(
            upload(i, row) for i, row in enumerate(data["media_upload_steps"])
        ),
        runtime_manifest=data,
        resolver=resolve,
    )


def read_packages(root: Path, package: str = "app.plugins") -> PluginCatalog:
    pending: dict[str, LoadedPlugin] = {}
    folders: dict[str, Path] = {}
    invalid: list[str] = []
    for folder in plugin_folders(root, package):
        try:
            item = read_package(folder, package)
        except (ValueError, KeyError, OSError, TypeError) as error:
            invalid.append(folder.name)
            logger.warning("Skipping backend plugin %s: %s", folder.name, error)
            continue
        if item.info.id in pending:
            raise ValueError(
                f"Duplicate backend plugin: {item.info.id} ({folders[item.info.id]} and {folder})"
            )
        pending[item.info.id] = item
        folders[item.info.id] = folder
    ordered: dict[str, LoadedPlugin] = {}
    while pending:
        ready = sorted(k for k, v in pending.items() if set(v.info.requires) <= ordered.keys())
        if not ready:
            invalid.extend(pending)
            unresolved = unresolved_requirements(
                ((f"{key} ({folders[key]})", item.info.requires) for key, item in pending.items()),
                ordered.keys(),
            )
            logger.warning("Unresolved plugin dependencies: %s", unresolved)
            break
        for key in ready:
            ordered[key] = pending.pop(key)
    return PluginCatalog(tuple(ordered.values()), tuple(invalid), folders)
