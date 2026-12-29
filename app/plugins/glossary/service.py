"""Glossary term administration, optimistic locking and operation replay."""

from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import String, func, or_, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.content.publication import ContentPublication
from app.modules.maintenance.glossary_tags import tag_counts, tag_key
from app.modules.maintenance.glossary_terms import (
    checked_article_relations,
    checked_relations,
    detail,
    lock_glossary,
    operation_fingerprint,
    replay_operation,
    resolved_media,
    row_feature_media_id,
    validate_targets,
)
from app.modules.media.locking import lock_references
from app.modules.settings.cache_event_schema import CacheChange

from .models import GlossaryOperation, GlossaryTerm
from .public_terms import resolved_feature_images
from .schemas import (
    GlossaryDetail,
    GlossaryList,
    GlossaryListItem,
    GlossaryMatchRule,
    GlossaryQuery,
    GlossaryStatus,
    GlossaryUpdate,
)


async def update_term(
    session: AsyncSession,
    actor: Actor,
    term_id: UUID,
    payload: GlossaryUpdate,
    config: Settings | None = None,
) -> GlossaryDetail:
    await lock_references(session)
    fingerprint = operation_fingerprint(
        {
            "term_id": str(term_id),
            "expected_revision": payload.expected_revision,
            "fields": payload.fields.model_dump(mode="json"),
        }
    )
    replayed = await replay_operation(session, payload.operation_id, fingerprint, config)
    if replayed is not None:
        return replayed
    await lock_glossary(session)
    row = await session.scalar(
        select(GlossaryTerm).where(GlossaryTerm.id == term_id).with_for_update()
    )
    if row is None:
        raise AuthFailure(404, 40436, "术语不存在")
    if row.revision != payload.expected_revision:
        raise AuthFailure(409, 40938, "术语已在其他窗口更新，请载入最新版本")
    await validate_targets(session, payload.fields, exclude_id=term_id)
    body = [block.model_dump(mode="json") for block in payload.fields.body]
    await resolved_media(
        session,
        config,
        body,
        strict=True,
        feature_media_id=payload.fields.feature_media_id,
        share_image_media_id=payload.fields.share_image_media_id,
    )
    now = datetime.now(UTC)
    previous_slug = row.slug
    previous_status = row.status
    row.relations = await checked_relations(
        session, term_id, payload.fields, previous=row.relations
    )
    row.article_relations = await checked_article_relations(
        session, payload.fields, previous=row.article_relations
    )
    row.language = payload.fields.language
    row.slug = payload.fields.slug
    row.title = payload.fields.title
    row.summary = payload.fields.summary
    row.feature_media_id = str(payload.fields.feature_media_id or "")
    row.seo = payload.fields.stored()
    row.show_image_viewer = payload.fields.show_image_viewer
    row.body_markdown = ""
    row.body = body
    row.aliases = payload.fields.aliases
    if payload.fields.tags is not None:
        row.tags = payload.fields.tags
    row.auto_match_title = payload.fields.auto_match_title
    row.match_rules = (
        [rule.model_dump(mode="json") for rule in payload.fields.match_rules]
        if payload.fields.match_rules is not None
        else None
    )
    row.status = payload.fields.status
    row.revision += 1
    row.updated_by = actor.id
    row.updated_at = now
    if row.status == "published" and (previous_status != "published" or row.published_at is None):
        row.published_at = now
    session.add(
        GlossaryOperation(
            operation_id=payload.operation_id,
            term_id=row.id,
            actor_id=actor.id,
            fingerprint=fingerprint,
            revision=row.revision,
            created_at=now,
        )
    )
    await session.flush()
    if config and "published" in {previous_status, row.status}:
        await ContentPublication(session, config).stage(
            CacheChange(
                "content_withdrawn" if row.status != "published" else "projection_changed",
                row.id,
                tuple(
                    f"/glossary/{slug}"
                    for slug in (
                        previous_slug if previous_status == "published" else None,
                        row.slug if row.status == "published" else None,
                    )
                    if slug
                ),
            )
        )
    result = await detail(session, row, config)
    result.workflow_id = session.info.get("publication_ids", {}).get(row.id)
    return result


async def list_terms(
    session: AsyncSession,
    query: GlossaryQuery,
    config: Settings | None = None,
) -> GlossaryList:
    conditions = []
    if query.status != "all":
        conditions.append(GlossaryTerm.status == query.status)
    if query.language:
        conditions.append(GlossaryTerm.language == query.language)
    if query.tag and tag_key(query.tag):
        conditions.append(GlossaryTerm.tag_keys.contains([tag_key(query.tag)]))
    if query.search.strip():
        needle = f"%{query.search.strip()}%"
        conditions.append(
            or_(
                GlossaryTerm.title.ilike(needle),
                GlossaryTerm.slug.ilike(needle),
                GlossaryTerm.summary.ilike(needle),
                sql_cast(GlossaryTerm.aliases, String).ilike(needle),
                sql_cast(GlossaryTerm.tags, String).ilike(needle),
            )
        )
    where = conditions or [GlossaryTerm.id.is_not(None)]
    total = int(
        await session.scalar(select(func.count()).select_from(GlossaryTerm).where(*where)) or 0
    )
    rows = (
        await session.scalars(
            select(GlossaryTerm)
            .where(*where)
            .order_by(GlossaryTerm.updated_at.desc(), GlossaryTerm.id)
            .offset((query.page - 1) * query.page_size)
            .limit(query.page_size)
        )
    ).all()
    features = await resolved_feature_images(session, config, list(rows))
    return GlossaryList(
        items=[
            GlossaryListItem(
                id=row.id,
                language=row.language,
                slug=row.slug,
                title=row.title,
                summary=row.summary,
                feature_media_id=row_feature_media_id(row),
                feature_image=features.get(row.feature_media_id) if row.feature_media_id else None,
                show_image_viewer=row.show_image_viewer,
                aliases=row.aliases,
                tags=row.tags,
                auto_match_title=row.auto_match_title,
                match_rules=[GlossaryMatchRule.model_validate(rule) for rule in row.match_rules]
                if row.match_rules is not None
                else None,
                status=cast(GlossaryStatus, row.status),
                revision=row.revision,
                updated_at=row.updated_at,
                published_at=row.published_at,
            )
            for row in rows
        ],
        popular_tags=[
            name for name, _ in await tag_counts(session, language=query.language, limit=20)
        ],
        total=total,
        page=query.page,
        page_size=query.page_size,
    )


async def read_term(
    session: AsyncSession,
    term_id: UUID,
    config: Settings | None = None,
) -> GlossaryDetail:
    row = await session.get(GlossaryTerm, term_id)
    if row is None:
        raise AuthFailure(404, 40436, "术语不存在")
    return await detail(session, row, config)
