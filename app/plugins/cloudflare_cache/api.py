"""Only settings administrators may bind zones or manage public cache entries."""

from datetime import datetime
from typing import Annotated

import httpx2 as httpx
from cryptography.fernet import InvalidToken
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
from .targets import Results, Search, search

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


class Destination(PublicModel):
    hostname: str
    zone_id: str


class TestPath(Destination):
    path: str = Field(max_length=1024)


class ManualPurge(Destination):
    revision: int = Field(ge=1)
    paths: list[Annotated[str, Field(min_length=1, max_length=2048)]] = Field(
        min_length=1, max_length=30
    )


class Diagnosis(PublicModel):
    zone_verified: bool
    message: str


def checked_token(b: SaveBinding) -> str:
    token = b.token.get_secret_value().strip() if b.token else ""
    if not 16 <= len(token) <= 512 or not token.isascii() or not token.isprintable():
        raise AuthFailure(422, 42289, "请检查 API Token")
    return token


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
            token = checked_token(b)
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


async def saved(
    ctx: PluginRequestContext, dest: Destination | SaveBinding
) -> tuple[StoredBinding, str]:
    settings = ctx.runtime.settings
    site = await SettingsService(ctx.session, settings).site()
    value = site.data.get(KEY, {})
    if isinstance(dest, ManualPurge) and dest.revision != value.get("revision"):
        raise AuthFailure(409, 40989, "配置已变化，请刷新")
    for item in value.get("bindings", []):
        b = StoredBinding.model_validate(item)
        if (
            b.hostname == dest.hostname
            and b.zone_id == dest.zone_id
            and (not isinstance(dest, SaveBinding) or dest.zone == b.zone)
        ):
            try:
                token = cipher(settings, b).decrypt(b.encrypted.encode()).decode()
            except InvalidToken:
                raise AuthFailure(422, 42289, "无法读取已保存的令牌，请重新填写") from None
            await ctx.session.rollback()
            return b, token
    raise AuthFailure(404, 40489, "未找到匹配的绑定，请填写令牌或重新保存")


@router.post("/targets", response_model=PublicResponse[Results])
async def targets(payload: Search, ctx: PluginRequest) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await search(ctx.session, payload), headers={"Cache-Control": "private, no-store"}
    )


async def diagnose(client: httpx.AsyncClient, b: Binding, token: str) -> Diagnosis:
    headers = {"Authorization": "Bearer " + token}
    try:
        zone = await client.get(
            f"https://api.cloudflare.com/client/v4/zones/{b.zone_id}", headers=headers
        )
        if zone.is_success:
            data = zone.json()
            result = data.get("result") or {}
            if not data.get("success") or result.get("name") != b.zone:
                raise AuthFailure(422, 42289, "托管区域名称与 Zone ID 不匹配")
            if result.get("status") != "active":
                raise AuthFailure(422, 42289, "托管区域尚未激活")
            return Diagnosis(
                zone_verified=True, message="已核对托管区域，状态正常。清理权限需通过手动清理验证。"
            )
        if zone.status_code not in (401, 403, 404):
            raise AuthFailure(502, 50289, "区域查询失败，请检查 Zone ID 或稍后重试")
        # Purge-only tokens may not be authorized to read the zone.
        response = await client.get(
            "https://api.cloudflare.com/client/v4/user/tokens/verify", headers=headers
        )
        if response.is_success and (response.json().get("result") or {}).get("status") == "active":
            return Diagnosis(
                zone_verified=False,
                message="令牌有效，未能核对区域。请检查 Zone ID 或区域读取权限。",
            )
        raise AuthFailure(422, 42289, "无法验证令牌和区域，请检查令牌、Zone ID 和授权范围")
    except (httpx.HTTPError, ValueError, AttributeError):
        raise AuthFailure(502, 50289, "无法读取 Cloudflare 响应，请稍后重试") from None


@router.post("/debug", response_model=PublicResponse[Diagnosis])
async def debug(payload: SaveBinding, ctx: PluginRequest) -> JSONResponseSuccess:
    if payload.token:
        token = checked_token(payload)
    else:
        _, token = await saved(ctx, payload)
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=4) as client:
        return JSONResponseSuccess(
            data=await diagnose(client, payload, token),
            headers={"Cache-Control": "private, no-store"},
        )


async def clear(ctx: PluginRequestContext, payload: ManualPurge | TestPath) -> int:
    b, token = await saved(ctx, payload)
    paths = tuple(payload.paths) if isinstance(payload, ManualPurge) else (payload.path,)
    try:
        files = urls(b.model_copy(update={"home": False}), paths, ())
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=6) as client:
            await send(client, b, token, files)
    except PublicationFailure as exc:
        raise AuthFailure(422, 42289, str(exc)) from None
    return len(files)


@router.post("/purge", response_model=PublicResponse[int])
async def manual(payload: ManualPurge, ctx: PluginRequest) -> JSONResponseSuccess:
    return JSONResponseSuccess(data=await clear(ctx, payload))


@router.post("/test", response_model=PublicResponse[bool])
async def test(payload: TestPath, ctx: PluginRequest) -> JSONResponseSuccess:
    await clear(ctx, payload)
    return JSONResponseSuccess(data=True)
