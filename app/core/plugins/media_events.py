"""Transactional hooks for committed media intent, before its database commit."""

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.config import Settings
    from app.modules.media.models import MediaAsset

MediaOperation = Literal["put", "visibility", "delete"]
MediaEventHandler = Callable[
    ["AsyncSession", "MediaAsset", MediaOperation, "Settings"], Awaitable[None]
]


async def stage_media_event(
    session: "AsyncSession", asset: "MediaAsset", operation: MediaOperation, settings: "Settings"
) -> None:
    from sqlalchemy import select

    from app.core.plugins.loader import plugin_catalog
    from app.core.plugins.state import plugin_availability
    from app.modules.content.models import SiteSettings

    catalog = plugin_catalog()
    if not any(plugin.media_event_handler for plugin in catalog.plugins):
        return
    data = await session.scalar(select(SiteSettings.data).where(SiteSettings.id == 1))
    if not data:
        return
    for plugin in plugin_availability(data, catalog).ready.values():
        handler = plugin.media_event_handler
        if handler is not None:
            await handler(session, asset, operation, settings)
