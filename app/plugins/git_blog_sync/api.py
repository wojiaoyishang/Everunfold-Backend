"""Browser-only management and a separately signed provider endpoint."""

from typing import cast
from uuid import UUID

from fastapi import APIRouter, Query, Request
from sqlalchemy import select

from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.plugin_sdk import JSONResponseSuccess, PluginRequest, PluginRequestContext, PublicResponse

from .config import (
    DeleteResult,
    FileList,
    HookResult,
    Provider,
    RuleList,
    RuleView,
    SaveRule,
    read_secret,
)
from .models import SyncRule
from .rules import can_sync, enqueue, files, find, save, view
from .webhooks import MAX_BODY, accepts, verify

admin = APIRouter()
hooks = APIRouter()


def manager(ctx: PluginRequestContext) -> Actor:
    if ctx.actor is None or not ctx.actor.allows("settings:write"):
        raise AuthFailure(403, 40389, "需要管理设置的权限")
    return ctx.actor


@admin.get("/configuration", response_model=PublicResponse[RuleList])
async def configuration(ctx: PluginRequest) -> JSONResponseSuccess:
    manager(ctx)
    rows = await ctx.session.scalars(
        select(SyncRule).order_by(SyncRule.repository, SyncRule.branch, SyncRule.id)
    )
    return JSONResponseSuccess(data=RuleList(rules=[view(row) for row in rows]))


@admin.put("/configuration/{identity}", response_model=PublicResponse[RuleView])
async def save_rule(identity: UUID, payload: SaveRule, ctx: PluginRequest) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await save(ctx.session, ctx.runtime.settings, manager(ctx), identity, payload)
    )


@admin.delete("/configuration/{identity}", response_model=PublicResponse[DeleteResult])
async def delete_rule(
    identity: UUID, ctx: PluginRequest, revision: int = Query(ge=1)
) -> JSONResponseSuccess:
    manager(ctx)
    rule = await find(ctx.session, identity, lock=True)
    if rule.revision != revision:
        raise AuthFailure(409, 40989, "规则已更新，请重新读取")
    await ctx.session.delete(rule)
    return JSONResponseSuccess(data=DeleteResult(deleted=True))


@admin.get("/configuration/{identity}/files", response_model=PublicResponse[FileList])
async def list_files(identity: UUID, ctx: PluginRequest) -> JSONResponseSuccess:
    actor = manager(ctx)
    rule = await find(ctx.session, identity)
    return JSONResponseSuccess(data=FileList(files=await files(ctx.session, rule, actor)))


@admin.post("/configuration/{identity}/sync", response_model=PublicResponse[RuleView])
async def resync(identity: UUID, ctx: PluginRequest) -> JSONResponseSuccess:
    if not can_sync(manager(ctx)):
        raise AuthFailure(403, 40389, "需要编辑内容的权限")
    row = await find(ctx.session, identity, lock=True)
    if not row.enabled:
        raise AuthFailure(409, 40989, "请先启用规则")
    if row.status != "queued":
        enqueue(row)
    return JSONResponseSuccess(data=view(row))


async def bounded_body(request: Request) -> bytes:
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "application/json"
    ):
        raise AuthFailure(415, 41589, "Webhook 需要 application/json")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY:
            raise AuthFailure(413, 41389, "Webhook 请求过大")
        body.extend(chunk)
    return bytes(body)


@hooks.post("/webhooks/{identity}", response_model=PublicResponse[HookResult])
async def webhook(identity: UUID, request: Request, ctx: PluginRequest) -> JSONResponseSuccess:
    row = await find(ctx.session, identity)
    if not row.enabled or not row.secret_ciphertext:
        raise AuthFailure(404, 40489, "同步规则不存在")
    secret = read_secret(ctx.runtime.settings, row.id, "webhook", row.secret_ciphertext)
    assert secret is not None
    revision = row.revision
    provider = cast(Provider, row.provider)
    notice = verify(provider, secret, request.headers, await bounded_body(request))
    if provider == "github" and notice.event == "ping":
        return JSONResponseSuccess(data=HookResult(status="ping"))
    if not accepts(notice, provider, row.repository, row.branch):
        return JSONResponseSuccess(data=HookResult(status="ignored"))

    row = await find(ctx.session, identity, lock=True)
    if not row.enabled or row.revision != revision:
        raise AuthFailure(409, 40989, "同步规则已变化，请重投")
    if notice.delivery in row.deliveries:
        return JSONResponseSuccess(data=HookResult(status="duplicate"))
    row.deliveries = [*row.deliveries[-127:], notice.delivery]
    enqueue(row)
    return JSONResponseSuccess(data=HookResult(status="queued"), status_code=202)
