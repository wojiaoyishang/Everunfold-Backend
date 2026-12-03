"""Reconcile the latest branch snapshot, coalescing notifications without holding a webhook lock."""

import asyncio
import hashlib
import logging
from datetime import UTC, datetime, timedelta
from typing import cast

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import Database
from app.core.jobs.service import available
from app.modules.auth.models import User
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings

from .config import PLUGIN_ID, Provider, SyncSource, read_secret
from .models import SyncRule
from .rules import can_sync
from .sync import synchronize
from .transport import SyncError

log = logging.getLogger(__name__)


class Superseded(Exception):
    """Configuration changed while the worker was reading the repository."""


async def actor_for(session: AsyncSession, rule: SyncRule, *, lock: bool = False) -> Actor:
    query = select(User).where(User.id == rule.actor_id)
    if lock:
        query = query.with_for_update(read=True).execution_options(populate_existing=True)
    user = await session.scalar(query)
    actor = Actor.browser(user) if user else None
    if not actor or not can_sync(actor):
        raise AuthFailure(403, 40389, "规则所有者缺少所需权限")
    return actor


async def reconcile_one(session: AsyncSession, settings: Settings) -> dict[str, int]:
    if PLUGIN_ID not in await available(session):
        return {"processed": 0}
    due = await session.scalars(
        select(SyncRule)
        .where(
            SyncRule.enabled,
            SyncRule.status == "queued",
            SyncRule.next_at <= datetime.now(UTC),
        )
        .order_by(SyncRule.next_at)
        .limit(16)
    )
    for rule in due:
        # Lock the source, not its configuration row. Incoming hooks can enqueue during HTTP I/O.
        scope = "\0".join((PLUGIN_ID, rule.provider, rule.repository, rule.branch))
        lock_id = int.from_bytes(hashlib.sha256(scope.encode()).digest()[:8], signed=True)
        if not await session.scalar(select(func.pg_try_advisory_xact_lock(lock_id))):
            continue
        queued_revision = rule.revision
        current = await session.get(SyncRule, rule.id, populate_existing=True)
        if (
            not current
            or current.revision != queued_revision
            or not current.enabled
            or current.status != "queued"
            or current.next_at > datetime.now(UTC)
        ):
            continue
        revision, generation, identity = current.revision, current.generation, current.id
        try:
            async with session.begin_nested(), asyncio.timeout(540):
                actor = await actor_for(session, rule)
                source = SyncSource(
                    id=identity,
                    provider=cast(Provider, rule.provider),
                    repository=rule.repository,
                    branch=rule.branch,
                    paths=tuple(rule.paths),
                    access_token=read_secret(settings, identity, "access", rule.token_ciphertext),
                    generation=generation,
                )
                result = await synchronize(session, settings, source, actor)
                # Fence the same authorities as the route at commit time.
                await session.scalar(
                    select(SiteSettings)
                    .where(SiteSettings.id == 1)
                    .with_for_update(read=True)
                    .execution_options(populate_existing=True)
                )
                if PLUGIN_ID not in await available(session):
                    raise Superseded()
                current_actor = await actor_for(session, rule, lock=True)
                if current_actor.permissions != actor.permissions:
                    raise Superseded()
                current = await session.get(
                    SyncRule, identity, with_for_update=True, populate_existing=True
                )
                if not current or not current.enabled or current.revision != revision:
                    raise Superseded()
                current.last_synced_commit = result.commit
                if current.generation == generation:
                    current.status = "synced"
                    current.attempts = 0
                    current.last_error = (
                        f"{len(result.conflicts)} 个草稿存在人工修改，请查看关联文件"
                        if result.conflicts
                        else None
                    )
            return {
                "processed": 1,
                "created": result.created,
                "updated": result.updated,
                "unchanged": result.unchanged,
                "conflicts": len(result.conflicts),
            }
        except Superseded:
            return {"processed": 0}
        except (SyncError, AuthFailure, TimeoutError) as exc:
            if isinstance(exc, SyncError):
                reason = str(exc)
            elif isinstance(exc, TimeoutError):
                reason = "同步超时"
            else:
                reason = "请检查规则所有者权限和后端凭据配置"
        except Exception as exc:
            # Provider exceptions can include authenticated URLs. Record only their type.
            log.error("Git blog sync rule %s failed (%s)", identity, type(exc).__name__)
            reason = "仓库同步失败，请检查 Worker 运行记录"
        current = await session.get(
            SyncRule, identity, with_for_update=True, populate_existing=True
        )
        if (
            current
            and current.revision == revision
            and current.generation == generation
            and current.enabled
        ):
            current.attempts += 1
            current.last_error = reason[:250]
            log.warning(
                "Git blog sync rule %s failed on attempt %d: %s",
                identity,
                current.attempts,
                current.last_error,
            )
            if current.attempts >= 3:
                current.status = "failed"
            else:
                current.next_at = datetime.now(UTC) + timedelta(seconds=30 * current.attempts)
        return {"processed": 1, "failed": 1}
    return {"processed": 0}


async def deliver(config: Settings) -> dict[str, int]:
    db = Database(config.database.url.get_secret_value())
    try:
        async with db.session() as session, session.begin():
            return await reconcile_one(session, config)
    finally:
        await db.close()
