"""One-hop term references, computed from the same prose rules used in article footnotes."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings
from app.modules.settings.schemas import GlossaryPreferences

from .content_matching import searchable_source, term_hits
from .models import GlossaryTerm
from .schemas import RelatedTerm, TermRelationPreview, TermRelations


def reference(row: GlossaryTerm, *, manual: bool) -> RelatedTerm:
    return RelatedTerm(
        id=row.id,
        slug=row.slug,
        title=row.title,
        language=row.language,
        summary=row.summary,
        source="manual" if manual else "auto",
    )


async def resolve(
    session: AsyncSession,
    term_id: UUID,
    language: str,
    body: list[dict[str, object]],
    summary: str,
    choices: list[dict[str, str]],
) -> TermRelations:
    settings = await session.get(SiteSettings, 1)
    site = settings.data.get("site", {}) if settings else {}
    options = GlossaryPreferences.model_validate(site.get("glossary", {}))
    blocks: list[dict[str, object]] = (
        body
        if any(str(block.get("content", "")).strip() for block in body)
        else [{"content": summary}]
    )
    source = searchable_source(blocks) if options.auto_match else ""
    manual = [UUID(item["target_id"]) for item in choices if item["mode"] == "include"]
    hidden = {UUID(item["target_id"]) for item in choices if item["mode"] == "exclude"}
    result = TermRelations(term_id=term_id, terms=[])
    if not manual and not source.strip():
        return result
    statement = (
        select(GlossaryTerm)
        .options(
            load_only(
                GlossaryTerm.id,
                GlossaryTerm.language,
                GlossaryTerm.slug,
                GlossaryTerm.title,
                GlossaryTerm.summary,
                GlossaryTerm.aliases,
                GlossaryTerm.auto_match_title,
                GlossaryTerm.match_rules,
            )
        )
        .where(GlossaryTerm.id != term_id, GlossaryTerm.status == "published")
    )
    if language != "*":
        statement = statement.where(GlossaryTerm.language.in_((language, "*")))
    if not source.strip():
        statement = statement.where(GlossaryTerm.id.in_(manual))
    rows = {row.id: row for row in await session.scalars(statement) if row.id not in hidden}
    for target_id in manual:
        target = rows.pop(target_id, None)
        if target:
            result.terms.append(reference(target, manual=True))
    # Match only the source, never a target's body. A → B → A stays two independent edges.
    matches: list[tuple[int, int, int, UUID]] = []
    for row in rows.values():
        hits = term_hits(row, source)
        if hits:
            matches.append(min((hit.start, -hit.priority, -len(hit.text), row.id) for hit in hits))
    for _, _, _, target_id in sorted(matches)[: options.max_matches_per_page]:
        result.terms.append(reference(rows[target_id], manual=False))
    return result


async def related_terms(
    session: AsyncSession, term_id: UUID, language: str | None
) -> TermRelations:
    row = await session.get(GlossaryTerm, term_id)
    if not row or row.status != "published" or (language and row.language not in (language, "*")):
        raise AuthFailure(404, 40436, "术语不存在")
    return await resolve(
        session, row.id, language or row.language, row.body, row.summary, row.relations
    )


async def preview_related_terms(
    session: AsyncSession, payload: TermRelationPreview
) -> TermRelations:
    return await resolve(
        session,
        payload.term_id,
        payload.language,
        [block.model_dump(mode="json") for block in payload.body],
        payload.summary,
        [],
    )
