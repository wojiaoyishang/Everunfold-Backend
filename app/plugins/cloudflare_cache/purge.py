import asyncio
import base64
import hmac
import os
import re
from urllib.parse import quote

import httpx2 as httpx
from cryptography.fernet import Fernet
from pydantic import Field, SecretStr, field_validator

from app.core.config import Settings
from app.core.database import Database
from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings
from app.modules.settings.languages import language_catalog
from app.plugin_sdk import PublicationContext, PublicationFailure, PublicModel

KEY = "_cloudflare_cache"


class Binding(PublicModel):
    hostname: str = Field(max_length=253)
    zone: str = Field(max_length=253)
    zone_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    enabled: bool = True
    home: bool = False

    @field_validator("hostname", "zone")
    @classmethod
    def domain(cls, value: str) -> str:
        value = value.lower().strip().rstrip(".")
        if "." not in value or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in value.split(".")
        ):
            raise ValueError("请输入有效的域名")
        return value


class SaveBinding(Binding):
    token: SecretStr | None = None


class StoredBinding(Binding):
    encrypted: str


def cipher(settings: Settings, b: Binding) -> Fernet:
    master = os.environ.get(settings.auth.application_master_key_env, "")
    if not 43 <= len(master) <= 256:
        raise AuthFailure(503, 50389, "请先配置应用加密密钥")
    domain = f"everunfold.cloudflare.v1:{b.hostname}:{b.zone_id}:{b.zone}"
    return Fernet(base64.urlsafe_b64encode(hmac.digest(master.encode(), domain.encode(), "sha256")))


def urls(b: Binding, paths: tuple[str, ...], prefixes: tuple[str, ...]) -> list[str]:
    result = []
    for path in (*paths, *(("/",) if b.home else ())):
        if (
            not path.startswith("/")
            or path.startswith("//")
            or any(x in path for x in ("?", "#", "\\", "\r", "\n"))
        ):
            raise PublicationFailure("缓存路径无效", retryable=False)
        encoded = quote(re.sub("%(?![0-9a-fA-F]{2})", "%25", path), safe="/%:@!$&'()*+,;=-._~")
        for prefix in ("", *prefixes):
            result.append("https://" + b.hostname + prefix + encoded)
    return list(dict.fromkeys(result))


async def send(client: httpx.AsyncClient, b: Binding, token: str, files: list[str]) -> None:
    try:
        response = await client.post(
            f"https://api.cloudflare.com/client/v4/zones/{b.zone_id}/purge_cache",
            json={"files": files},
            headers={"Authorization": "Bearer " + token},
        )
    except httpx.HTTPError:
        raise PublicationFailure("无法连接 Cloudflare") from None
    if response.status_code in (401, 403):
        raise PublicationFailure("请检查 Zone ID 和缓存清理权限", retryable=False)
    if response.status_code == 429 or response.status_code >= 500:
        raise PublicationFailure("Cloudflare 暂时不可用")
    if not response.is_success or response.json().get("success") is not True:
        raise PublicationFailure("Cloudflare 未接受清理请求", retryable=False)


async def purge(ctx: PublicationContext) -> None:
    db = Database(ctx.settings.database.url.get_secret_value())
    try:
        async with db.session() as session:
            site = await session.get(SiteSettings, 1)
            if not site or site.source_epoch != ctx.event.source_epoch:
                raise PublicationFailure("发布来源已变更", retryable=False)
            bindings = [
                StoredBinding.model_validate(b)
                for b in site.data.get(KEY, {}).get("bindings", [])
                if b["enabled"]
            ]
            prefixes = tuple(
                x.prefix
                for x in (await language_catalog(session)).languages
                if x.enabled and x.prefix
            )
    finally:
        await db.close()
    if not bindings:
        await ctx.progress("未配置启用的域名，已跳过", 0, 0)
        return
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=5) as client:

        async def clear(b: StoredBinding) -> int:
            files = urls(b, ctx.event.paths, prefixes)
            if not files:
                return 0
            token = cipher(ctx.settings, b).decrypt(b.encrypted.encode()).decode()
            for i in range(0, len(files), 30):
                await send(client, b, token, files[i : i + 30])
            return len(files)

        await ctx.progress("正在提交清理请求", 0, len(bindings))
        outcomes = await asyncio.gather(*(clear(b) for b in bindings), return_exceptions=True)
        for b, outcome in zip(bindings, outcomes, strict=True):
            if isinstance(outcome, PublicationFailure):
                raise PublicationFailure(f"{b.hostname} · {outcome}", retryable=outcome.retryable)
            if isinstance(outcome, BaseException):
                raise PublicationFailure(f"{b.hostname} · 清理失败")
        count = sum(x for x in outcomes if isinstance(x, int))
        message = (
            (
                "、".join(dict.fromkeys(b.hostname for b in bindings))[:100]
                + f" · 已受理 {count} 个网址"
            )
            if count
            else "没有匹配的网址，已跳过"
        )
        await ctx.progress(message, len(bindings), len(bindings))
