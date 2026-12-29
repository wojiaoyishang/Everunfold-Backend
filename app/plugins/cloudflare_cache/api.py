"""Only settings administrators may bind zones or issue a test purge."""

from datetime import datetime

import httpx2 as httpx
from fastapi import APIRouter
from pydantic import Field
from sqlalchemy import select

from app.modules.auth.service import AuthFailure
from app.modules.settings.models import CacheEventDelivery, CacheEventRecord, SettingsAudit
from app.modules.settings.service import SettingsService
from app.plugin_sdk import (
    JSONResponseSuccess,
    PluginRequest,
    PluginRequestContext,
    PublicationFailure,
    PublicModel,
    PublicResponse,
)

from .purge import KEY, Binding, SaveBinding, StoredBinding, cipher, send, urls

router = APIRouter()


class Save(PublicModel):
    revision: int = Field(ge=0)
    bindings: list[SaveBinding] = Field(max_length=8)


class Log(PublicModel):
    date: datetime
    status: str
    message: str
    revision: int


class Configuration(PublicModel):
    revision: int
    bindings: list[Binding]
    history: list[Log]


class TestPath(PublicModel):
    hostname: str
    zone_id: str
    path: str = Field(max_length=1024)


async def view(ctx: PluginRequestContext) -> JSONResponseSuccess:
    site = await SettingsService(ctx.session, ctx.runtime.settings).site()
    value = site.data.get(KEY, {})
    history = []
    for event, row in await ctx.session.execute(
        select(CacheEventRecord, CacheEventDelivery)
        .join(CacheEventDelivery)
        .where(
            CacheEventDelivery.plugin_id.in_(
                ["synced:core.cloudflare-cache", "withdrawn:core.cloudflare-cache"]
            ),
            CacheEventRecord.data["source_epoch"].astext == str(site.source_epoch),
        )
        .order_by(CacheEventRecord.data["occurred_at"].astext.desc())
        .limit(12)
    ):
        history.append(
            Log(
                date=event.data["occurred_at"],
                status=row.status,
                message=(row.progress or {}).get("message", ""),
                revision=event.data["revision"],
            )
        )
    return JSONResponseSuccess(
        data=Configuration(
            revision=value.get("revision", 0),
            bindings=[
                Binding(**{k: b[k] for k in Binding.model_fields})
                for b in value.get("bindings", [])
            ],
            history=history,
        ),
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/configuration", response_model=PublicResponse[Configuration])
async def read(ctx: PluginRequest) -> JSONResponseSuccess:
    return await view(ctx)


@router.put("/configuration", response_model=PublicResponse[Configuration])
async def save(payload: Save, ctx: PluginRequest) -> JSONResponseSuccess:
    assert ctx.actor
    settings = ctx.runtime.settings
    site = await SettingsService(ctx.session, settings).site(locked=True)
    old = site.data.get(KEY, {})
    if payload.revision != old.get("revision", 0):
        raise AuthFailure(409, 40989, "配置已变化，请刷新")
    bindings = []
    seen = set()
    for b in payload.bindings:
        if (b.hostname, b.zone_id) in seen:
            raise AuthFailure(422, 42289, "域名和 Zone ID 重复")
        seen.add((b.hostname, b.zone_id))
        encrypted = next(
            (
                x["encrypted"]
                for x in old.get("bindings", [])
                if (x["hostname"], x["zone_id"], x["zone"]) == (b.hostname, b.zone_id, b.zone)
            ),
            None,
        )
        if b.token:
            token = b.token.get_secret_value().strip()
            if not 16 <= len(token) <= 512 or not token.isascii() or not token.isprintable():
                raise AuthFailure(422, 42289, "请检查 API Token")
            encrypted = cipher(settings, b).encrypt(token.encode()).decode()
        if not encrypted:
            raise AuthFailure(422, 42289, "新增或更换域名和区域时需要填写 API Token")
        bindings.append({**b.model_dump(exclude={"token"}), "encrypted": encrypted})
    site.data = {**site.data, KEY: {"revision": payload.revision + 1, "bindings": bindings}}
    ctx.session.add(
        SettingsAudit(
            user_id=ctx.actor.id,
            resource="cloudflare-cache",
            revision=payload.revision + 1,
            changes={"bindings": len(bindings)},
        )
    )
    await ctx.session.commit()
    return await view(ctx)


@router.post("/test", response_model=PublicResponse[bool])
async def test(payload: TestPath, ctx: PluginRequest) -> JSONResponseSuccess:
    settings = ctx.runtime.settings
    site = await SettingsService(ctx.session, settings).site()
    for item in site.data.get(KEY, {}).get("bindings", []):
        b = StoredBinding.model_validate(item)
        if b.hostname == payload.hostname and b.zone_id == payload.zone_id:
            token = cipher(settings, b).decrypt(b.encrypted.encode()).decode()
            await ctx.session.rollback()
            try:
                async with httpx.AsyncClient(
                    follow_redirects=False, trust_env=False, timeout=6
                ) as client:
                    await send(
                        client,
                        b,
                        token,
                        urls(b.model_copy(update={"home": False}), (payload.path,), ()),
                    )
            except PublicationFailure as exc:
                raise AuthFailure(422, 42289, str(exc)) from None
            return JSONResponseSuccess(data=True)
    raise AuthFailure(404, 40489, "请先保存域名配置")
