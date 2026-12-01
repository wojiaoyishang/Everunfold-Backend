"""Glossary hook administration, operation replay and public surface queries."""

from datetime import UTC, datetime
from typing import Literal, cast
from uuid import UUID

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.content.models import Content
from app.modules.maintenance.glossary_terms import (
    lock_glossary,
    operation_fingerprint,
    resolved_media,
    row_feature_media_id,
)
from app.modules.pages.models import ManagedPage

from .models import GlossaryHook, GlossaryHookOperation, GlossaryTerm
from .public_terms import public_item
from .schemas import (
    GlossaryBlock,
    GlossaryHookArchive,
    GlossaryHookCreate,
    GlossaryHookFields,
    GlossaryHookItem,
    GlossaryHookList,
    GlossaryHookMode,
    GlossaryHookQuery,
    GlossaryHookScope,
    GlossaryHookStatus,
    GlossaryHookTarget,
    GlossaryHookUpdate,
    PublicGlossaryDetail,
    PublicGlossaryHook,
    PublicGlossaryHooks,
)


async def validate_hook_targets(
    session: AsyncSession,
    fields: GlossaryHookFields,
) -> None:
    pages = {target.id for target in fields.targets if target.kind == "page"}
    if pages:
        published_pages = await session.scalars(
            select(ManagedPage.id).where(
                ManagedPage.id.in_(pages),
                ManagedPage.deleted_at.is_(None),
                ManagedPage.published.is_not(None),
            )
        )
        if pages != set(published_pages):
            raise AuthFailure(422, 42239, "触发目标不存在或尚未公开")

    contents = {(target.id, target.kind) for target in fields.targets if target.kind != "page"}
    if contents:
        published = await session.execute(
            select(Content.id, Content.kind).where(
                Content.id.in_({identity for identity, _ in contents}),
                Content.publication_status == "published",
                Content.visibility == "public",
            )
        )
        if contents != {(identity, kind) for identity, kind in published}:
            raise AuthFailure(422, 42239, "触发目标不存在或尚未公开")


def admin_hook_item(
    hook: GlossaryHook,
    term: GlossaryTerm,
) -> GlossaryHookItem:
    return GlossaryHookItem(
        id=hook.id,
        term=public_item(term),
        mode=cast(GlossaryHookMode, hook.mode),
        selector=hook.selector,
        script=hook.script,
        scope=cast(GlossaryHookScope, hook.scope),
        targets=[GlossaryHookTarget.model_validate(value) for value in hook.targets],
        enabled=hook.enabled,
        priority=hook.priority,
        status=cast(GlossaryHookStatus, hook.status),
        revision=hook.revision,
        updated_at=hook.updated_at,
    )


async def hook_detail(
    session: AsyncSession,
    hook_id: UUID,
) -> GlossaryHookItem:
    row = (
        await session.execute(
            select(GlossaryHook, GlossaryTerm)
            .join(GlossaryTerm, GlossaryTerm.id == GlossaryHook.term_id)
            .where(GlossaryHook.id == hook_id)
        )
    ).one_or_none()
    if row is None:
        raise AuthFailure(404, 40439, "术语触发不存在")
    return admin_hook_item(row.GlossaryHook, row.GlossaryTerm)


async def replay_hook_operation(
    session: AsyncSession,
    operation_id: UUID,
    fingerprint: str,
) -> GlossaryHookItem | None:
    operation = await session.get(GlossaryHookOperation, operation_id)
    if operation is None:
        return None
    if operation.fingerprint != fingerprint:
        raise AuthFailure(409, 40939, "同一操作编号不能用于不同触发请求")
    return await hook_detail(session, operation.hook_id)


async def create_hook(
    session: AsyncSession,
    actor: Actor,
    payload: GlossaryHookCreate,
) -> GlossaryHookItem:
    fingerprint = operation_fingerprint(payload.model_dump(mode="json"))
    replayed = await replay_hook_operation(session, payload.operation_id, fingerprint)
    if replayed is not None:
        return replayed
    await lock_glossary(session)
    if await session.get(GlossaryHook, payload.hook_id) is not None:
        raise AuthFailure(409, 40939, "术语触发标识已存在")
    term = await session.get(GlossaryTerm, payload.term_id)
    if term is None:
        raise AuthFailure(404, 40436, "术语不存在")
    if payload.fields.mode == "script" and actor.role != "admin":
        raise AuthFailure(403, 40339, "只有管理员可以创建 JavaScript 页面触发")
    await validate_hook_targets(session, payload.fields)
    now = datetime.now(UTC)
    hook = GlossaryHook(
        id=payload.hook_id,
        term_id=payload.term_id,
        mode=payload.fields.mode,
        selector=payload.fields.selector,
        script=payload.fields.script,
        scope=payload.fields.scope,
        targets=[target.model_dump(mode="json") for target in payload.fields.targets],
        enabled=payload.fields.enabled,
        priority=payload.fields.priority,
        status="active",
        revision=1,
        created_by=actor.id,
        updated_by=actor.id,
        created_at=now,
        updated_at=now,
    )
    session.add(hook)
    await session.flush()
    session.add(
        GlossaryHookOperation(
            operation_id=payload.operation_id,
            hook_id=hook.id,
            actor_id=actor.id,
            fingerprint=fingerprint,
            revision=1,
            created_at=now,
        )
    )
    await session.flush()
    return admin_hook_item(hook, term)


async def update_hook(
    session: AsyncSession,
    actor: Actor,
    hook_id: UUID,
    payload: GlossaryHookUpdate,
) -> GlossaryHookItem:
    fingerprint = operation_fingerprint(
        {
            "hook_id": str(hook_id),
            "expected_revision": payload.expected_revision,
            "term_id": str(payload.term_id),
            "fields": payload.fields.model_dump(mode="json"),
        }
    )
    replayed = await replay_hook_operation(session, payload.operation_id, fingerprint)
    if replayed is not None:
        return replayed
    await lock_glossary(session)
    hook = await session.scalar(
        select(GlossaryHook).where(GlossaryHook.id == hook_id).with_for_update()
    )
    if hook is None:
        raise AuthFailure(404, 40439, "术语触发不存在")
    if hook.revision != payload.expected_revision:
        raise AuthFailure(409, 40940, "术语触发已在其他窗口更新")
    term = await session.get(GlossaryTerm, payload.term_id)
    if term is None:
        raise AuthFailure(404, 40436, "术语不存在")
    if payload.fields.mode == "script" and actor.role != "admin":
        raise AuthFailure(403, 40339, "只有管理员可以修改 JavaScript 页面触发")
    await validate_hook_targets(session, payload.fields)
    now = datetime.now(UTC)
    hook.term_id = payload.term_id
    hook.mode = payload.fields.mode
    hook.selector = payload.fields.selector
    hook.script = payload.fields.script
    hook.scope = payload.fields.scope
    hook.targets = [target.model_dump(mode="json") for target in payload.fields.targets]
    hook.enabled = payload.fields.enabled
    hook.priority = payload.fields.priority
    hook.status = "active"
    hook.revision += 1
    hook.updated_by = actor.id
    hook.updated_at = now
    session.add(
        GlossaryHookOperation(
            operation_id=payload.operation_id,
            hook_id=hook.id,
            actor_id=actor.id,
            fingerprint=fingerprint,
            revision=hook.revision,
            created_at=now,
        )
    )
    await session.flush()
    return admin_hook_item(hook, term)


async def archive_hook(
    session: AsyncSession,
    actor: Actor,
    hook_id: UUID,
    payload: GlossaryHookArchive,
) -> GlossaryHookItem:
    fingerprint = operation_fingerprint(
        {
            "hook_id": str(hook_id),
            "expected_revision": payload.expected_revision,
            "status": "archived",
        }
    )
    replayed = await replay_hook_operation(session, payload.operation_id, fingerprint)
    if replayed is not None:
        return replayed
    await lock_glossary(session)
    row = (
        await session.execute(
            select(GlossaryHook, GlossaryTerm)
            .join(GlossaryTerm, GlossaryTerm.id == GlossaryHook.term_id)
            .where(GlossaryHook.id == hook_id)
            .with_for_update()
        )
    ).one_or_none()
    if row is None:
        raise AuthFailure(404, 40439, "术语触发不存在")
    hook = row.GlossaryHook
    if hook.revision != payload.expected_revision:
        raise AuthFailure(409, 40940, "术语触发已在其他窗口更新")
    now = datetime.now(UTC)
    hook.status = "archived"
    hook.enabled = False
    hook.revision += 1
    hook.updated_by = actor.id
    hook.updated_at = now
    session.add(
        GlossaryHookOperation(
            operation_id=payload.operation_id,
            hook_id=hook.id,
            actor_id=actor.id,
            fingerprint=fingerprint,
            revision=hook.revision,
            created_at=now,
        )
    )
    await session.flush()
    return admin_hook_item(hook, row.GlossaryTerm)


async def list_hooks(session: AsyncSession, query: GlossaryHookQuery) -> GlossaryHookList:
    conditions = []
    if query.status != "all":
        conditions.append(GlossaryHook.status == query.status)
    if query.term_id is not None:
        conditions.append(GlossaryHook.term_id == query.term_id)
    if query.search.strip():
        needle = f"%{query.search.strip()}%"
        conditions.append(
            or_(
                GlossaryTerm.title.ilike(needle),
                GlossaryHook.selector.ilike(needle),
            )
        )
    where = conditions or [GlossaryHook.id.is_not(None)]
    joined = (
        select(GlossaryHook, GlossaryTerm)
        .join(GlossaryTerm, GlossaryTerm.id == GlossaryHook.term_id)
        .where(*where)
    )
    total = int(
        await session.scalar(select(func.count()).select_from(joined.order_by(None).subquery()))
        or 0
    )
    rows = (
        await session.execute(
            joined.order_by(
                GlossaryHook.status,
                GlossaryHook.priority.desc(),
                GlossaryHook.updated_at.desc(),
                GlossaryHook.id,
            )
            .offset((query.page - 1) * query.page_size)
            .limit(query.page_size)
        )
    ).all()
    return GlossaryHookList(
        items=[admin_hook_item(row.GlossaryHook, row.GlossaryTerm) for row in rows],
        total=total,
        page=query.page,
        page_size=query.page_size,
    )


async def public_hooks(
    session: AsyncSession,
    surface: Literal["article", "shuoshuo", "page", "code"],
    content_id: UUID | None,
    page_id: UUID | None,
    language: str | None,
    config: Settings | None = None,
) -> PublicGlossaryHooks:
    scope: ColumnElement[bool] = GlossaryHook.scope == "all"
    target_id = page_id if surface == "page" else content_id
    if surface != "code" and target_id is not None:
        scope = or_(
            scope,
            and_(
                GlossaryHook.scope == "content",
                GlossaryHook.targets.contains([{"kind": surface, "id": str(target_id)}]),
            ),
        )
    statement = (
        select(GlossaryHook, GlossaryTerm)
        .join(GlossaryTerm, GlossaryTerm.id == GlossaryHook.term_id)
        .where(
            GlossaryHook.status == "active",
            GlossaryHook.enabled.is_(True),
            GlossaryTerm.status == "published",
            scope,
        )
    )
    if language:
        statement = statement.where(
            or_(GlossaryTerm.language == language, GlossaryTerm.language == "*")
        )
    rows = (
        await session.execute(
            statement.order_by(
                GlossaryHook.priority.desc(),
                GlossaryHook.updated_at.desc(),
                GlossaryHook.id,
            ).limit(50)
        )
    ).all()
    hooks: list[PublicGlossaryHook] = []
    latest = datetime(1970, 1, 1, tzinfo=UTC)
    for row in rows:
        feature_media_id = row_feature_media_id(row.GlossaryTerm)
        media_urls = await resolved_media(
            session,
            config,
            row.GlossaryTerm.body,
            strict=False,
            feature_media_id=feature_media_id,
        )
        item = public_item(
            row.GlossaryTerm,
            media_urls.get(str(feature_media_id)) if feature_media_id else None,
        )
        term = PublicGlossaryDetail(
            **item.model_dump(),
            body=[GlossaryBlock.model_validate(block) for block in row.GlossaryTerm.body],
            media_urls=media_urls,
        )
        hooks.append(
            PublicGlossaryHook(
                id=row.GlossaryHook.id,
                mode=cast(GlossaryHookMode, row.GlossaryHook.mode),
                selector=row.GlossaryHook.selector,
                script=row.GlossaryHook.script,
                scope=cast(GlossaryHookScope, row.GlossaryHook.scope),
                priority=row.GlossaryHook.priority,
                term=term,
            )
        )
        latest = max(latest, row.GlossaryHook.updated_at, row.GlossaryTerm.updated_at)
    return PublicGlossaryHooks(revision=latest.isoformat(), hooks=hooks)
