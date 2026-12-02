"""Discover authored release metadata; import the Python entry only on activation."""

import hashlib
import importlib
import json
import logging
import re
from pathlib import Path
from threading import Lock

from app.core.plugins.assets import backend_preview, parse_asset_reference, public_asset
from app.core.plugins.definition import Plugin
from app.core.plugins.loader import (
    LoadedPlugin,
    PluginCatalog,
    build_context,
    directory_digest,
    plugin_folders,
    register_plugin,
    unresolved_requirements,
)
from app.modules.settings.extensions_schemas import BackendPluginInfo

logger = logging.getLogger(__name__)

_METADATA_FIELDS = {
    "id",
    "title",
    "version",
    "description",
    "author",
    "homepage",
    "license",
    "preview",
    "readme",
    "requires",
}


def read_package(folder: Path, package: str) -> LoadedPlugin:
    if not re.fullmatch(r"[a-z][a-z0-9_]*", folder.name) or folder.is_symlink():
        raise ValueError(f"Invalid backend plugin directory: {folder}")
    index = folder / "plugin-index.json"
    if index.is_symlink() or not index.is_file():
        raise ValueError(f"Missing plugin-index.json for {folder.name}")
    entry = folder / "plugin.py"
    if entry.is_symlink() or not entry.is_file():
        raise ValueError(f"Missing plugin.py for {folder.name}")
    data = json.loads(index.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("format") != 3 or set(data) != {"format", "info"}:
        raise ValueError(f"Expected format 3 plugin metadata in {index}")
    metadata = data["info"]
    if not isinstance(metadata, dict) or set(metadata) - _METADATA_FIELDS:
        raise ValueError(f"Unexpected plugin metadata fields in {index}")
    source = directory_digest(folder)
    canonical = json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode()
    build = hashlib.sha256(source.encode() + b"\0" + canonical).hexdigest()
    info = BackendPluginInfo.model_validate({**metadata, "build": build})
    if info.preview.startswith("@assets/"):
        _, _, relative = parse_asset_reference(info.preview, info.id)
        if public_asset(folder, relative) is None:
            raise ValueError(f"Plugin preview asset is missing: {relative}")
    info.preview = backend_preview(info.preview, info.id)

    lock = Lock()
    loaded: LoadedPlugin | None = None

    def resolve() -> LoadedPlugin:
        nonlocal loaded
        with lock, build_context(f"{info.id} ({folder})"):
            if loaded is None:
                if directory_digest(folder) != source:
                    raise ValueError("Plugin files changed after discovery; restart this process")
                module = importlib.import_module(f"{package}.{folder.name}.plugin")
                plugin = getattr(module, "plugin", None)
                if not isinstance(plugin, Plugin):
                    raise ValueError("Entry must export a Plugin object")
                loaded = register_plugin(plugin, info)
            return loaded

    return LoadedPlugin(info=info, resolver=resolve)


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
        identity = item.info.id
        if identity in folders:
            # No directory may win an ambiguous ID, even when a third package claims it.
            pending.pop(identity, None)
            conflict = f"Duplicate backend plugin: {identity} ({folders[identity]} and {folder})"
            invalid.append(conflict)
            logger.warning("%s", conflict)
            continue
        pending[identity] = item
        folders[identity] = folder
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
    return PluginCatalog(
        tuple(ordered.values()), tuple(invalid), {key: folders[key] for key in ordered}
    )
