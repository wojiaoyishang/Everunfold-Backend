"""Short-lived, shared IP bans for failed browser login credentials."""

from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from fastapi import Request
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis_keys import redis_key
from app.core.request_ip import STORE_KEY, SavedRequestIPPolicy, ip_report
from app.core.runtime import Runtime
from app.modules.auth.accounts_schemas import LoginBan, LoginBanList, LoginGuardPolicy
from app.modules.auth.security_settings import ACCESS_KEY, login_guard_settings
from app.modules.auth.service import AuthFailure, InvalidLoginCredential
from app.modules.content.models import SiteSettings

PAGE_SIZE = 25

# Use the Redis clock on every API worker. A blocked retry never extends the ban.
_CHECK = """
local until_at = tonumber(redis.call('ZSCORE', KEYS[1], ARGV[1]) or 0)
return math.max(0, until_at - tonumber(redis.call('TIME')[1]))
"""
_FAIL = """
local now = tonumber(redis.call('TIME')[1])
local until_at = tonumber(redis.call('ZSCORE', KEYS[1], ARGV[1]) or 0)
if until_at > now then return until_at - now end
local window = tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now - window)
redis.call('ZADD', KEYS[2], now, ARGV[5])
redis.call('EXPIRE', KEYS[2], window)
if redis.call('ZCARD', KEYS[2]) < tonumber(ARGV[3]) then return 0 end
redis.call('DEL', KEYS[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
local duration = tonumber(ARGV[4])
redis.call('ZADD', KEYS[1], now + duration, ARGV[1])
redis.call('EXPIRE', KEYS[1], 604800)
return duration
"""
_LIST = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', redis.call('TIME')[1])
return {redis.call('ZCARD', KEYS[1]),
        redis.call('ZREVRANGE', KEYS[1], ARGV[1], ARGV[2], 'WITHSCORES')}
"""


async def guard_state(session: AsyncSession) -> tuple[LoginGuardPolicy, int, SavedRequestIPPolicy]:
    row = (
        await session.execute(
            select(SiteSettings.data[ACCESS_KEY], SiteSettings.data[STORE_KEY]).where(
                SiteSettings.id == 1
            )
        )
    ).one_or_none()
    policy, epoch = login_guard_settings((row[0] if row else None) or {})
    return policy, epoch, SavedRequestIPPolicy.model_validate((row[1] if row else None) or {})


def client_address(request: Request, policy: SavedRequestIPPolicy) -> str | None:
    report = ip_report(request.scope, policy, True)
    if report["trusted_proxy"] and report["client_ip_source"] == "peer":
        return None
    if report["peer_ip"] is None and request.client and "peer" in (policy.source, policy.fallback):
        # A local non-IP ASGI transport has no forwarding-header trust.
        return request.client.host or None
    return report["client_ip"]


async def rate_limit_address(request: Request, session: AsyncSession) -> str:
    from app.modules.settings.request_ip import read_ip_policy

    return require_address(client_address(request, await read_ip_policy(session)))


def require_address(address: str | None) -> str:
    if not address:
        raise AuthFailure(503, 50379, "登录来源无法确认，请检查可信代理配置")
    return address


class LoginBans:
    def __init__(self, runtime: Runtime, epoch: int) -> None:
        self.redis = runtime.redis
        self.prefix = redis_key(runtime.settings, "login-guard", str(epoch))
        self.bans = self.prefix + ":bans"

    def failures(self, address: str) -> str:
        return self.prefix + ":failures:" + address

    async def script(self, script: str, keys: list[str], *args: str | int) -> Any:
        try:
            command = self.redis.eval(script, len(keys), *keys, *map(str, args))
            return await cast(Awaitable[Any], command)
        except RedisError as exc:
            raise AuthFailure(503, 50379, "登录防护暂时不可用，请稍后重试") from exc

    async def check(self, address: str) -> None:
        retry = int(await self.script(_CHECK, [self.bans], address))
        if retry:
            raise AuthFailure(429, 42979, "此来源登录失败过多，请稍后重试", retry)

    async def failed(self, address: str, policy: LoginGuardPolicy) -> None:
        retry = int(
            await self.script(
                _FAIL,
                [self.bans, self.failures(address)],
                address,
                policy.window_minutes * 60,
                policy.max_failures,
                policy.ban_minutes * 60,
                uuid4().hex,
            )
        )
        if retry:
            raise AuthFailure(429, 42979, "此来源登录失败过多，请稍后重试", retry)

    async def listing(self, page: int = 1) -> LoginBanList:
        offset = (page - 1) * PAGE_SIZE
        total, rows = await self.script(_LIST, [self.bans], offset, offset + PAGE_SIZE - 1)
        return LoginBanList(
            items=[
                LoginBan(address=ip.decode(), expires_at=datetime.fromtimestamp(int(expiry), UTC))
                for ip, expiry in zip(rows[::2], rows[1::2], strict=True)
            ],
            total=total,
            page=page,
            page_size=PAGE_SIZE,
        )

    async def release(self, address: str) -> None:
        await self.script(
            "redis.call('DEL', KEYS[2]); return redis.call('ZREM', KEYS[1], ARGV[1])",
            [self.bans, self.failures(address)],
            address,
        )


@asynccontextmanager
async def guard_login(
    request: Request, session: AsyncSession, runtime: Runtime
) -> AsyncIterator[str]:
    policy, epoch, ip_policy = await guard_state(session)
    address = require_address(client_address(request, ip_policy))
    if not policy.enabled:
        yield address
        return
    bans = LoginBans(runtime, epoch)
    await bans.check(address)
    try:
        yield address
    except InvalidLoginCredential:
        await bans.failed(address, policy)
        raise
