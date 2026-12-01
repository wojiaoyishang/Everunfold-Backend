"""Produce the data-only runtime index while building a trusted plugin release."""

import json
import shutil
from contextlib import ExitStack
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from fastapi.routing import iter_route_contexts
from starlette.routing import Mount, WebSocketRoute

from app.core.jobs.definitions import TaskDefinition
from app.core.jobs.parameters import parameters_schema
from app.core.plugins.build_lock import index_lock
from app.core.plugins.definition import Plugin, _FunctionPlugin
from app.core.plugins.loader import LoadedPlugin, build_context, compile_packages


def _task_index(task: TaskDefinition) -> dict[str, Any]:
    with build_context(f"Task {task.id}"):
        return {
            **{
                field.name: getattr(task, field.name)
                for field in fields(task)
                if field.name not in {"parameters", "load_parameters", "packaged_schema"}
            },
            "schema": parameters_schema(task),
        }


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
        "tasks": [_task_index(task) for task in item.tasks],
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


@dataclass(frozen=True)
class _PendingIndex:
    target: Path
    replacement: Path
    backup: Path | None
    owner: str


def build_indexes(root: Path, package: str = "app.plugins", *, check: bool = False) -> None:
    if not root.is_dir():
        return
    with index_lock(root), ExitStack() as temporary:
        staged: list[_PendingIndex] = []
        for release in compile_packages(root, package):
            index = release.folder / "plugin-index.json"
            owner = f"{release.plugin.info.id} ({release.folder})"
            with build_context(owner):
                if index.is_symlink():
                    raise ValueError("Release index must be a regular file")
                body = (
                    json.dumps(
                        package_index(release.plugin, release.source_digest),
                        ensure_ascii=False,
                        indent=2,
                    )
                    + "\n"
                )
                if index.is_file() and index.read_text(encoding="utf-8") == body:
                    continue
                if check:
                    raise ValueError(f"Rebuild plugin index: {index}")
                scratch = Path(
                    temporary.enter_context(
                        TemporaryDirectory(prefix=".plugin-index-", dir=release.folder)
                    )
                )
                replacement = scratch / "release.json"
                replacement.write_text(body, encoding="utf-8")
                backup = scratch / "previous.json" if index.exists() else None
                if backup is not None:
                    shutil.copy2(index, backup)
                staged.append(_PendingIndex(index, replacement, backup, owner))

        # Commit only after the entire catalog has been validated and serialized.
        with ExitStack() as rollback:
            for pending in staged:
                with build_context(pending.owner):
                    pending.replacement.replace(pending.target)
                if pending.backup is None:
                    rollback.callback(pending.target.unlink)
                else:
                    rollback.callback(pending.backup.replace, pending.target)
            rollback.pop_all()
