"""Media delivery totals for administrators, without credentials or source paths."""

from fastapi import APIRouter

from app.modules.content.models import SiteSettings
from app.modules.settings.media_mirror_schemas import (
    MediaMirrorNodeStatus,
    configured_media_mirror,
)
from app.plugin_sdk import JSONResponseSuccess, PluginRequest, PublicResponse

from .outbox import queue_status

router = APIRouter()


@router.get("/status", response_model=PublicResponse[dict[str, MediaMirrorNodeStatus]])
async def status(ctx: PluginRequest) -> JSONResponseSuccess:
    site = await ctx.session.get(SiteSettings, 1)
    if site is None:
        return JSONResponseSuccess(data={})
    config = ctx.runtime.settings
    targets = configured_media_mirror(site.data, config.media_mirror).settings.targets
    summaries = await queue_status(ctx.session, config, site.source_epoch, list(targets))
    return JSONResponseSuccess(data=summaries)
