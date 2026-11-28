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
    from app.core.plugins.state import enabled_ids, installed_info
    from app.modules.content.models import SiteSettings

    subscribers = [plugin for plugin in plugin_catalog().plugins if plugin.media_event_handler]
    if not subscribers:
        return
    data = await session.scalar(select(SiteSettings.data).where(SiteSettings.id == 1))
    if not data:
        return
    enabled = enabled_ids(data)
    installed = {item.id: item.build for item in installed_info(data)}
    for plugin in subscribers:
        handler = plugin.media_event_handler
        if (
            handler is not None
            and plugin.info.id in enabled
            and installed.get(plugin.info.id) == plugin.info.build
        ):
            await handler(session, asset, operation, settings)
