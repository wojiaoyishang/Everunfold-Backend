"""Transactional term creation shared by package imports and the glossary editor."""

import hashlib
import json
import unicodedata
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.content.editor_schema import EditorSettings
from app.modules.content.editor_service import editor_media
from app.modules.content.models import Content
from app.modules.content.publication import ContentPublication
from app.modules.content.schemas import MediaURL
from app.modules.media.locking import lock_references
from app.modules.settings.cache_event_schema import CacheChange

from .glossary_models import (
    GlossaryOperation,
    GlossaryTerm,
    article_conditions,
)
from .glossary_schemas import (
    GlossaryBlock,
    GlossaryCreate,
    GlossaryDetail,
    GlossaryFields,
    GlossaryMatchRule,
    GlossaryRelation,
    GlossarySeo,
    GlossaryStatus,
)


def alias_key(value: str) -> str:
    return unicodedata.normalize("NFKC", " ".join(value.split())).casefold()


def term_targets(fields: GlossaryFields) -> list[str]:
    values = [fields.title] if fields.auto_match_title else []
    values.extend(fields.aliases)
    if fields.match_rules is not None:
        values.extend(
            rule.pattern for rule in fields.match_rules if rule.enabled and rule.kind == "literal"
        )
    unique: dict[str, str] = {}
    for value in values:
        unique.setdefault(alias_key(value), value)
    return list(unique.values())


def operation_fingerprint(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


async def resolved_media(
    session: AsyncSession,
    config: Settings | None,
    body: list[dict[str, object]],
    *,
    strict: bool,
    feature_media_id: UUID | None = None,
    share_image_media_id: UUID | None = None,
) -> dict[str, MediaURL]:
    return await editor_media(
        session,
        config,
        json.dumps(body, ensure_ascii=False),
        EditorSettings(cover_media_id=feature_media_id, share_image_media_id=share_image_media_id),
        strict=strict,
    )


def row_feature_media_id(row: GlossaryTerm) -> UUID | None:
    return UUID(row.feature_media_id) if row.feature_media_id else None


async def detail(
    session: AsyncSession,
    row: GlossaryTerm,
    config: Settings | None = None,
) -> GlossaryDetail:
    feature_media_id = row_feature_media_id(row)
    seo = GlossarySeo.model_validate(row.seo)
    media_urls = await resolved_media(
        session,
        config,
        row.body,
        strict=False,
        feature_media_id=feature_media_id,
        share_image_media_id=seo.share_image_media_id,
    )
    return GlossaryDetail(
        **seo.model_dump(),
        id=row.id,
        language=row.language,
        slug=row.slug,
        title=row.title,
        summary=row.summary,
        feature_media_id=feature_media_id,
        show_image_viewer=row.show_image_viewer,
        aliases=row.aliases,
        tags=row.tags,
        relations=[GlossaryRelation.model_validate(edge) for edge in row.relations],
        article_relations=[GlossaryRelation.model_validate(edge) for edge in row.article_relations],
        auto_match_title=row.auto_match_title,
        match_rules=[GlossaryMatchRule.model_validate(rule) for rule in row.match_rules]
        if row.match_rules is not None
        else None,
        status=cast(GlossaryStatus, row.status),
        revision=row.revision,
        updated_at=row.updated_at,
        published_at=row.published_at,
        body=[GlossaryBlock.model_validate(block) for block in row.body],
        feature_image=media_urls.get(str(feature_media_id)) if feature_media_id else None,
        share_image_url=share_url(media_urls, seo),
        media_urls=media_urls,
        created_by=row.created_by,
        updated_by=row.updated_by,
    )


def share_url(media: dict[str, MediaURL], seo: GlossarySeo) -> str | None:
    image = media.get(str(seo.share_image_media_id))
    return image.original if image else None


async def lock_glossary(session: AsyncSession) -> None:
    """Serialize glossary writes so wildcard and language-specific targets cannot race."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": "everunfold:glossary"},
    )


async def validate_targets(
    session: AsyncSession,
    fields: GlossaryFields,
    *,
    exclude_id: UUID | None = None,
) -> None:
    claimed = {alias_key(value): value for value in term_targets(fields)}
    statement = select(GlossaryTerm).where(GlossaryTerm.status != "archived")
    if exclude_id is not None:
        statement = statement.where(GlossaryTerm.id != exclude_id)
    for row in (await session.scalars(statement)).all():
        overlaps = fields.language == "*" or row.language == "*" or row.language == fields.language
        if not overlaps:
            continue
        if alias_key(row.slug) == alias_key(fields.slug):
            raise AuthFailure(409, 40936, f"公开路径“{fields.slug}”已被其他词条使用")
        row_targets = {
            alias_key(value)
            for value in term_targets(
                GlossaryFields.model_validate(
                    {
                        "language": row.language,
                        "slug": row.slug,
                        "title": row.title,
                        "summary": row.summary,
                        "body": row.body,
                        "aliases": row.aliases,
                        "auto_match_title": row.auto_match_title,
                        "match_rules": row.match_rules,
                        "status": row.status,
                    }
                )
            )
        }
        conflict = next((value for key, value in claimed.items() if key in row_targets), None)
        if conflict is not None:
            raise AuthFailure(409, 40936, f"术语或别名“{conflict}”已被其他词条使用")


async def replay_operation(
    session: AsyncSession,
    operation_id: UUID,
    fingerprint: str,
    config: Settings | None = None,
) -> GlossaryDetail | None:
    operation = await session.get(GlossaryOperation, operation_id)
    if operation is None:
        return None
    if operation.fingerprint != fingerprint:
        raise AuthFailure(409, 40937, "同一操作编号不能用于不同请求")
    row = await session.get(GlossaryTerm, operation.term_id)
    if row is None:
        raise AuthFailure(409, 40937, "原操作对应的词条已不存在")
    result = await detail(session, row, config)
    result.workflow_id = session.info.get("publication_ids", {}).get(row.id)
    return result


async def checked_relations(
    session: AsyncSession,
    term_id: UUID,
    fields: GlossaryFields,
    *,
    previous: list[dict[str, str]] | None = None,
    importing: bool = False,
) -> list[dict[str, str]]:
    if fields.relations is None:
        return previous or []
    targets = {edge.target_id for edge in fields.relations}
    if term_id in targets:
        raise AuthFailure(422, 42245, "不能将词条关联到自身")
    # Keep inactive choices removable after a target changes language or is withdrawn.
    targets.difference_update(UUID(edge["target_id"]) for edge in previous or [])
    # A package can reference a later record (including reciprocal references).
    if targets and not importing:
        statement = select(GlossaryTerm.id).where(
            GlossaryTerm.id.in_(targets), GlossaryTerm.status == "published"
        )
        if fields.language != "*":
            statement = statement.where(GlossaryTerm.language.in_(("*", fields.language)))
        if set(await session.scalars(statement)) != targets:
            raise AuthFailure(422, 42245, "请选择相同语言或通用的已发布词条")
    return [edge.model_dump(mode="json") for edge in fields.relations]


async def checked_article_relations(
    session: AsyncSession,
    fields: GlossaryFields,
    *,
    previous: list[dict[str, str]] | None = None,
    importing: bool = False,
) -> list[dict[str, str]]:
    if fields.article_relations is None:
        return previous or []
    choices = [edge.model_dump(mode="json") for edge in fields.article_relations]
    targets = {UUID(edge["target_id"]) for edge in choices if edge not in (previous or [])}
    if targets and not importing:
        statement = select(Content.id).where(
            Content.id.in_(targets), *article_conditions(fields.language)
        )
        if set(await session.scalars(statement)) != targets:
            raise AuthFailure(422, 42245, "请选择同一语言下已发布的公开文章")
    return choices


async def create_term(
    session: AsyncSession,
    actor: Actor,
    payload: GlossaryCreate,
    config: Settings | None = None,
    *,
    importing: bool = False,
) -> GlossaryDetail:
    await lock_references(session)
    fingerprint = operation_fingerprint(payload.model_dump(mode="json"))
    replayed = await replay_operation(session, payload.operation_id, fingerprint, config)
    if replayed is not None:
        return replayed
    await lock_glossary(session)
    await validate_targets(session, payload.fields)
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
    row = GlossaryTerm(
        id=payload.term_id,
        language=payload.fields.language,
        slug=payload.fields.slug,
        title=payload.fields.title,
        summary=payload.fields.summary,
        feature_media_id=str(payload.fields.feature_media_id or ""),
        seo=payload.fields.stored(),
        show_image_viewer=payload.fields.show_image_viewer,
        body_markdown="",
        body=body,
        aliases=payload.fields.aliases,
        tags=payload.fields.tags or [],
        relations=await checked_relations(
            session, payload.term_id, payload.fields, importing=importing
        ),
        article_relations=await checked_article_relations(
            session, payload.fields, importing=importing
        ),
        auto_match_title=payload.fields.auto_match_title,
        match_rules=[rule.model_dump(mode="json") for rule in payload.fields.match_rules]
        if payload.fields.match_rules is not None
        else None,
        status=payload.fields.status,
        revision=1,
        created_by=actor.id,
        updated_by=actor.id,
        created_at=now,
        updated_at=now,
        published_at=now if payload.fields.status == "published" else None,
    )
    session.add(row)
    await session.flush()
    session.add(
        GlossaryOperation(
            operation_id=payload.operation_id,
            term_id=row.id,
            actor_id=actor.id,
            fingerprint=fingerprint,
            revision=1,
            created_at=now,
        )
    )
    await session.flush()
    if config and row.status == "published":
        await ContentPublication(session, config).stage(
            CacheChange("projection_changed", row.id, (f"/glossary/{row.slug}",))
        )
    return await detail(session, row, config)
