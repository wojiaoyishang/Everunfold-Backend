"""Media delivery totals for administrators, without credentials or source paths."""

from fastapi import APIRouter

from app.modules.content.models import SiteSettings
from app.modules.settings.media_mirror_schemas import MediaMirrorNodeStatus
from app.modules.settings.media_mirror_targets import desired_nodes
from app.plugin_sdk import JSONResponseSuccess, PluginRequest, PublicResponse

from .outbox import queue_status

router = APIRouter()


@router.get("/status", response_model=PublicResponse[dict[str, MediaMirrorNodeStatus]])
async def status(ctx: PluginRequest) -> JSONResponseSuccess:
    site = await ctx.session.get(SiteSettings, 1)
    if site is None:
        return JSONResponseSuccess(data={})
    config = ctx.runtime.settings
    nodes = await desired_nodes(ctx.session, config)
    summaries = await queue_status(ctx.session, config, site.source_epoch, nodes)
    return JSONResponseSuccess(data=summaries)
