"""Public package references and local directories for trusted plugins."""

import re
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

Side = Literal["backend", "frontend"]
PLUGIN_ID = r"[a-z][a-z0-9-]*(?:\.[a-z][a-z0-9-]*)+"
SEGMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")


def valid_asset_path(value: str) -> bool:
    return len(value) <= 1024 and all(SEGMENT.fullmatch(part) for part in value.split("/"))


def parse_asset_reference(
    ref: str, plugin_id: str, side: Side = "backend"
) -> tuple[Side, str, str]:
    if ref.startswith("@assets/"):
        relative = ref.removeprefix("@assets/")
    elif ref.startswith("@plugin-assets/"):
        parts = ref.removeprefix("@plugin-assets/").split("/")
        if parts[0] == "backend":
            side = "backend"
            parts.pop(0)
        elif parts[0] == "frontend":
            side = "frontend"
            parts.pop(0)
        plugin_id, *rest = parts
        relative = "/".join(rest)
    else:
        raise ValueError("Expected @assets/ or @plugin-assets/")
    if not re.fullmatch(PLUGIN_ID, plugin_id) or not valid_asset_path(relative):
        raise ValueError(f"Invalid plugin asset reference: {ref}")
    return side, plugin_id, relative


def qualified_asset_reference(ref: str, plugin_id: str) -> str:
    side, owner, path = parse_asset_reference(ref, plugin_id)
    return f"@plugin-assets/{side}/{owner}/{path}"


def backend_preview(ref: str, plugin_id: str) -> str:
    """Resolve backend previews locally. The selected frontend resolves its own origin."""
    if ref.startswith("@") and not ref.startswith("@plugin-assets/frontend/"):
        return asset_url(ref, plugin_id)
    return ref


def delivery_asset_url(ref: str, backend_origin: str | None) -> str:
    """The receiving frontend owns its same-site URL; backend assets need their own origin."""
    side, plugin_id, _ = parse_asset_reference(ref, "plugin.template")
    return (
        asset_url(
            ref,
            plugin_id,
            side=side,
            origins={"backend": backend_origin} if backend_origin else None,
        )
        if side == "frontend" or backend_origin
        else ""
    )


def asset_url(
    ref: str, plugin_id: str, *, side: Side = "backend", origins: Mapping[Side, str] | None = None
) -> str:
    """Resolve an asset on its owner's public origin. Relative URLs are local to the owner side."""
    target, owner, relative = parse_asset_reference(ref, plugin_id, side)
    origin = (origins or {}).get(target, "")
    if origin:
        parsed = urlsplit(origin)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Plugin assets require a public HTTP(S) origin")
        origin = f"{parsed.scheme}://{parsed.netloc}"
    elif target != side:
        raise ValueError(f"Missing public {target} origin for plugin asset")
    return f"{origin}/plugin-assets/{owner}/{relative}"


def public_asset(folder: Path, relative: str) -> Path | None:
    if not valid_asset_path(relative):
        return None
    path = folder / "assets"
    for part in ("", *relative.split("/")):
        path = path / part
        if path.is_symlink():
            return None
    return path if path.is_file() else None


def plugin_root(module_file: str) -> Path:
    """Use as SELF_DIR = plugin_root(__file__) in the entry or any child module."""
    for folder in Path(module_file).resolve().parents:
        if (folder / "plugin.py").is_file():
            return folder
    raise ValueError("File does not belong to a plugin")


async def active_plugin_directories(session: "AsyncSession") -> dict[str, Path]:
    """List the installed and usable plugins on this backend without importing them."""
    from app.core.plugins.loader import plugin_catalog
    from app.core.plugins.state import plugin_availability
    from app.modules.content.models import SiteSettings

    site = await session.get(SiteSettings, 1)
    catalog = plugin_catalog()
    return {
        identity: folder
        for identity in plugin_availability(site.data if site else {}, catalog).ready
        if (folder := catalog.directory(identity)) is not None
    }
