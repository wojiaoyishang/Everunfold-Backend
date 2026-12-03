"""Versioned repository configuration, credential isolation and bounded webhook coalescing."""

from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.config import Settings
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.content.draft_models import ContentDraft

from .bindings import GitBlogSyncBinding as SyncBinding
from .config import Provider, RuleView, SaveRule, Status, SyncFile, cipher
from .models import SyncRule


def view(row: SyncRule) -> RuleView:
    return RuleView(
        id=row.id,
        revision=row.revision,
        provider=cast(Provider, row.provider),
        repository=row.repository,
        branch=row.branch,
        paths=row.paths,
        enabled=row.enabled,
        secret_configured=bool(row.secret_ciphertext),
        token_configured=bool(row.token_ciphertext),
        status=cast(Status, row.status),
        last_error=row.last_error,
        last_synced_commit=row.last_synced_commit,
    )


def enqueue(row: SyncRule) -> None:
    row.generation += 1
    row.status = "queued"
    row.attempts = 0
    row.next_at = datetime.now(UTC)
    row.last_error = None


async def find(session: AsyncSession, identity: UUID, *, lock: bool = False) -> SyncRule:
    query = select(SyncRule).where(SyncRule.id == identity)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = await session.scalar(query)
    if row is None:
        raise AuthFailure(404, 40489, "同步规则不存在")
    return row


def can_sync(actor: Actor) -> bool:
    return actor.allows("settings:write") and actor.has("content:write")


def stored_secret(
    settings: Settings, identity: UUID, kind: str, incoming: SecretStr | None, current: str | None
) -> str | None:
    if incoming is None:
        return current
    raw = incoming.get_secret_value()
    if not raw:
        return None
    if kind == "webhook" and len(raw.encode()) < 16:
        raise AuthFailure(422, 42289, "Webhook 密钥请使用至少 16 字节")
    if kind == "access" and any(ord(c) < 33 or ord(c) > 126 for c in raw):
        raise AuthFailure(422, 42289, "访问令牌格式无效")
    return cipher(settings, identity, kind).encrypt(raw.encode()).decode()


def binding_scope(rule: SyncRule) -> tuple[ColumnElement[bool], ...]:
    return (
        SyncBinding.provider == rule.provider,
        SyncBinding.repository == rule.repository,
        SyncBinding.branch == rule.branch,
    )


async def save(
    session: AsyncSession, settings: Settings, actor: Actor, identity: UUID, data: SaveRule
) -> RuleView:
    if not can_sync(actor):
        raise AuthFailure(403, 40389, "需要管理设置及编辑内容的权限")
    # Serialize rare rule edits, including concurrent creation before a row exists.
    await session.execute(select(func.pg_advisory_xact_lock(730104286)))
    row = await session.get(SyncRule, identity, with_for_update=True, populate_existing=True)
    if (row.revision if row else 0) != data.revision:
        raise AuthFailure(409, 40989, "规则已更新，请重新读取")
    if row is None:
        if (await session.scalar(select(func.count()).select_from(SyncRule)) or 0) >= 128:
            raise AuthFailure(409, 40989, "同步规则已达上限")
        row = SyncRule(
            id=identity, revision=0, generation=0, deliveries=[], status="idle", attempts=0
        )
        session.add(row)
    else:
        changed = (row.provider, row.repository, row.branch) != (
            data.provider,
            data.repository,
            data.branch,
        )
        if changed and await session.scalar(
            select(SyncBinding.draft_id).where(*binding_scope(row)).limit(1)
        ):
            raise AuthFailure(409, 40989, "已有草稿关联此来源，请新建规则")
        if changed:
            if (row.provider, row.repository) != (data.provider, data.repository):
                row.secret_ciphertext = row.token_ciphertext = None
            row.last_synced_commit = None
            row.deliveries = []

    with session.no_autoflush:
        duplicate = await session.scalar(
            select(SyncRule.id).where(
                SyncRule.id != identity,
                SyncRule.provider == data.provider,
                SyncRule.repository == data.repository,
                SyncRule.branch == data.branch,
            )
        )
    if duplicate:
        raise AuthFailure(409, 40989, "此仓库分支已有规则，请在该规则中添加路径")
    row.provider, row.repository, row.branch = data.provider, data.repository, data.branch
    row.paths = data.paths
    row.actor_id = actor.id
    row.secret_ciphertext = stored_secret(
        settings, identity, "webhook", data.webhook_secret, row.secret_ciphertext
    )
    row.token_ciphertext = stored_secret(
        settings, identity, "access", data.access_token, row.token_ciphertext
    )
    if data.enabled and not row.secret_ciphertext:
        raise AuthFailure(422, 42289, "请先设置 Webhook 密钥")
    row.enabled = data.enabled
    row.revision += 1
    row.next_at = datetime.now(UTC)
    row.last_error = None
    if row.enabled:
        enqueue(row)
    else:
        row.status = "idle"
    await session.flush()
    return view(row)


async def files(session: AsyncSession, rule: SyncRule, actor: Actor) -> list[SyncFile]:
    query = (
        select(SyncBinding, ContentDraft.revision)
        .join(ContentDraft, SyncBinding.draft_id == ContentDraft.id)
        .where(*binding_scope(rule))
        .order_by(SyncBinding.path)
    )
    if not actor.has("content:read"):
        return []
    if actor.permissions["content:read"] == "own":
        query = query.where(ContentDraft.created_by == actor.id)
    return [
        SyncFile(
            path=binding.path,
            draft_id=binding.draft_id,
            revision=binding.revision,
            current_revision=rev,
            conflict=rev != binding.revision,
        )
        for binding, rev in await session.execute(query)
    ]
