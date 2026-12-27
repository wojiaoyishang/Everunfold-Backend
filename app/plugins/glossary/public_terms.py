"""Public glossary indices, term details and media projections."""

import json
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.core.config import Settings
from app.modules.auth.service import AuthFailure
from app.modules.content.editor_service import available_media, media_reference_ids
from app.modules.content.schemas import MediaURL
from app.modules.content.seo import SeoFields
from app.modules.maintenance.glossary_tags import tag_key
from app.modules.maintenance.glossary_terms import resolved_media, row_feature_media_id, share_url

from .models import GlossaryTerm
from .schemas import (
    GlossaryBlock,
    GlossarySeo,
    PublicGlossaryDetail,
    PublicGlossaryIndex,
    PublicGlossaryTerm,
)


async def resolved_feature_images(
    session: AsyncSession,
    config: Settings | None,
    rows: list[GlossaryTerm],
) -> dict[str, MediaURL]:
    ids = {feature_id for row in rows if (feature_id := row_feature_media_id(row))}
    return await available_media(session, config, ids)


async def term_media(
    session: AsyncSession, config: Settings | None, rows: list[GlossaryTerm]
) -> dict[UUID, dict[str, MediaURL]]:
    """Resolve the union once, but only expose the references owned by each term."""
    references: dict[UUID, set[UUID]] = {}
    for row in rows:
        if row.id in references:
            continue
        ids = media_reference_ids(json.dumps(row.body, ensure_ascii=False))
        if feature := row_feature_media_id(row):
            ids.add(feature)
        references[row.id] = ids
    all_ids = {key for ids in references.values() for key in ids}
    available = await available_media(session, config, all_ids)
    return {
        term: {str(key): available[str(key)] for key in ids if str(key) in available}
        for term, ids in references.items()
    }


def public_item(
    row: GlossaryTerm,
    feature_image: MediaURL | None = None,
) -> PublicGlossaryTerm:
    return PublicGlossaryTerm(
        id=row.id,
        language=row.language,
        slug=row.slug,
        title=row.title,
        summary=row.summary,
        feature_image=feature_image,
        show_image_viewer=row.show_image_viewer,
        aliases=row.aliases,
        tags=row.tags,
        path=f"/glossary/{row.slug}",
    )


async def public_index(
    session: AsyncSession,
    language: str | None,
    config: Settings | None = None,
    *,
    tag: str | None = None,
) -> PublicGlossaryIndex:
    statement = (
        select(GlossaryTerm)
        .where(GlossaryTerm.status == "published")
        .options(
            load_only(
                GlossaryTerm.id,
                GlossaryTerm.language,
                GlossaryTerm.slug,
                GlossaryTerm.title,
                GlossaryTerm.summary,
                GlossaryTerm.feature_media_id,
                GlossaryTerm.show_image_viewer,
                GlossaryTerm.aliases,
                GlossaryTerm.tags,
                GlossaryTerm.updated_at,
            )
        )
    )
    if language:
        statement = statement.where(
            or_(GlossaryTerm.language == language, GlossaryTerm.language == "*")
        )
    if tag and tag_key(tag):
        statement = statement.where(GlossaryTerm.tag_keys.contains([tag_key(tag)]))
    rows = (await session.scalars(statement.order_by(GlossaryTerm.title, GlossaryTerm.id))).all()
    features = await resolved_feature_images(session, config, list(rows))
    revision = max((row.updated_at for row in rows), default=datetime(1970, 1, 1, tzinfo=UTC))
    return PublicGlossaryIndex(
        revision=revision.isoformat(),
        terms=[
            public_item(row, features.get(row.feature_media_id) if row.feature_media_id else None)
            for row in rows
        ],
    )


async def public_term(
    session: AsyncSession,
    slug: str,
    language: str | None,
    config: Settings | None = None,
) -> PublicGlossaryDetail:
    statement = select(GlossaryTerm).where(
        GlossaryTerm.status == "published",
        GlossaryTerm.slug == slug,
    )
    if language:
        statement = statement.where(
            or_(GlossaryTerm.language == language, GlossaryTerm.language == "*")
        )
    row = await session.scalar(statement.order_by(GlossaryTerm.language.desc()))
    if row is None:
        raise AuthFailure(404, 40436, "术语不存在")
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
    item = public_item(
        row,
        media_urls.get(str(feature_media_id)) if feature_media_id else None,
    )
    return PublicGlossaryDetail(
        **item.model_dump(),
        **SeoFields.model_validate(seo.model_dump(exclude={"share_image_media_id"})).model_dump(),
        share_image_url=share_url(media_urls, seo),
        updated_at=row.updated_at,
        body=[GlossaryBlock.model_validate(block) for block in row.body],
        media_urls=media_urls,
    )
