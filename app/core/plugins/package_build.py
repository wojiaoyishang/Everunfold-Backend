"""Produce the data-only runtime index while building a trusted plugin release."""

import importlib
import json
from dataclasses import asdict, fields
from pathlib import Path
from typing import Any

from fastapi.routing import iter_route_contexts
from starlette.routing import Mount, WebSocketRoute

from app.core.jobs.parameters import parameters_schema
from app.core.plugins.definition import Plugin, _FunctionPlugin
from app.core.plugins.loader import LoadedPlugin, directory_digest, discover_plugins, plugin_folders


def package_index(item: LoadedPlugin, source: str) -> dict[str, Any]:
    plugin = item.definition
    if isinstance(plugin, _FunctionPlugin):
        lifecycle = bool(plugin._startup or plugin._shutdown)
    else:
        lifecycle = (
            type(plugin).startup != Plugin.startup or type(plugin).shutdown != Plugin.shutdown
        )
    native_routes = []
    for ctx in iter_route_contexts(item.router.routes):
        route = ctx.original_route
        kind = (
            "mount"
            if isinstance(route, Mount)
            else "websocket"
            if isinstance(route, WebSocketRoute)
            else "http"
        )
        native_routes.append(
            {
                "type": kind,
                "path": ctx.path,
                "name": ctx.name,
                "methods": sorted(ctx.methods) if ctx.methods else None,
            }
        )
    return {
        "format": 1,
        "source": source,
        "info": item.info.model_dump(mode="json"),
        "preview": plugin.preview,
        "shortcodes": [code.model_dump(mode="json") for code in item.shortcodes],
        "locales": {key: dict(mapping) for key, mapping in item.locales.items()},
        "tasks": [
            {
                **{
                    f.name: getattr(task, f.name)
                    for f in fields(task)
                    if f.name not in {"parameters", "load_parameters", "packaged_schema"}
                },
                "schema": parameters_schema(task),
            }
            for task in item.tasks
        ],
        "captcha": [c.description().model_dump(mode="json") for c in item.captcha],
        "notifications": [
            {f.name: getattr(n, f.name) for f in fields(n) if f.name != "deliver"}
            for n in item.notifications
        ],
        "notification_events": [asdict(event) for event in item.notification_events],
        "routes": [
            {**declaration, "name": route.name}
            for contribution in item.routes
            for declaration, route in zip(contribution.manifest(), contribution.routes, strict=True)
        ],
        "native_routes": native_routes,
        "lifecycle": lifecycle,
        "metrics": type(plugin).metrics != Plugin.metrics,
        "cache_events": bool(item.cache_event_handler),
        "business_events": bool(item.business_handler),
        "media_events": bool(item.media_event_handler),
        "general_settings": len(item.general_settings),
        "media_upload_steps": [
            {
                "id": step.id,
                "order": step.order,
                "timeout_seconds": step.timeout_seconds,
                "label": step.label,
                "failure_policy": "configured"
                if callable(step.failure_policy)
                else step.failure_policy,
            }
            for step in item.media_upload_steps
        ],
    }


def build_indexes(root: Path, package: str = "app.plugins", *, check: bool = False) -> None:
    catalog = discover_plugins(root, package)
    items = {item.info.id: item for item in catalog.plugins}
    for folder in plugin_folders(root, package):
        module = importlib.import_module(f"{package}.{folder.name}.plugin")
        item = items[module.plugin.id]
        index = folder / "plugin-index.json"
        body = (
            json.dumps(package_index(item, directory_digest(folder)), ensure_ascii=False, indent=2)
            + "\n"
        )
        if check:
            if not index.is_file() or index.read_text(encoding="utf-8") != body:
                raise ValueError(f"Rebuild plugin index: {folder.name}")
        elif not index.is_file() or index.read_text(encoding="utf-8") != body:
            pending = index.with_name(".plugin-index.tmp")
            pending.write_text(body, encoding="utf-8")
            pending.replace(index)
