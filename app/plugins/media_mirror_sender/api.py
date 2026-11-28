"""Media delivery totals for administrators, without credentials or source paths."""

from fastapi import APIRouter
from sqlalchemy import select

from app.modules.content.models import SiteSettings
from app.plugin_sdk import JSONResponseSuccess, PluginRequest, PublicResponse

from .outbox import queue_status
from .schemas import NodeStatus

router = APIRouter()


@router.get("/status", response_model=PublicResponse[dict[str, NodeStatus]])
async def status(ctx: PluginRequest) -> JSONResponseSuccess:
    epoch = await ctx.session.scalar(select(SiteSettings.source_epoch).where(SiteSettings.id == 1))
    summaries = await queue_status(ctx.session, ctx.runtime.settings, epoch) if epoch else {}
    return JSONResponseSuccess(data=summaries)
