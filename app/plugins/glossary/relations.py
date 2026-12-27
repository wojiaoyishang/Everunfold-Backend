"""Single-hop editorial choices, prose mentions in both directions and shared tags."""

from collections import Counter
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import case, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings
from app.modules.maintenance.glossary_prose import pattern_keys, prose_keys, term_source
from app.modules.maintenance.glossary_tags import tag_key
from app.modules.settings.schemas import GlossaryPreferences

from .content_matching import configured_rules, term_hits, term_rules
from .matching import MatchRule, evaluate_rules
from .models import GlossaryTerm
from .schemas import (
    RelatedTerm,
    RelationReason,
    TermRelationPreview,
    TermRelations,
)


@dataclass
class Candidate:
    item: RelatedTerm
    position: tuple[int, int, int]

    def rank(
        self, frequencies: Counter[str]
    ) -> tuple[int, int, float, tuple[int, int, int], str, UUID]:
        reasons = self.item.reasons
        shared = self.item.shared_tags
        both = "outgoing" in reasons and "incoming" in reasons
        tier = 0 if both else 1 if "outgoing" in reasons else 2 if "incoming" in reasons else 3
        rarity = sum(1 / frequencies[tag] for tag in shared)
        return tier, -len(shared), -rarity, self.position, self.item.title.casefold(), self.item.id


async def resolve(
    session: AsyncSession,
    term_id: UUID,
    language: str,
    source: str,
    source_keys: list[str],
    keys: list[str],
    rules: list[MatchRule],
    tags: list[str],
    choices: list[dict[str, str]],
) -> TermRelations:
    settings = await session.get(SiteSettings, 1)
    site = settings.data.get("site", {}) if settings else {}
    options = GlossaryPreferences.model_validate(site.get("glossary", {}))
    if not options.auto_match:
        source_keys, keys = [], []
    manual = [UUID(item["target_id"]) for item in choices if item["mode"] == "include"]
    hidden = {UUID(item["target_id"]) for item in choices if item["mode"] == "exclude"}
    tag_map = {tag_key(tag): tag for tag in tags}
    result = TermRelations(term_id=term_id, terms=[])
    if not (manual or source_keys or keys or tags):
        return result

    # GIN lookups are intentionally conservative. Stream only the candidate prose needed
    # for reverse checks, never load every JSON body or recursively resolve other terms.
    incoming = GlossaryTerm.prose_keys.overlap(keys) if keys else false()
    outgoing = GlossaryTerm.pattern_keys.overlap(source_keys) if source_keys else false()
    statement = (
        select(GlossaryTerm, outgoing, case((incoming, GlossaryTerm.prose), else_=""))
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
                GlossaryTerm.tag_keys,
                GlossaryTerm.relations,
            )
        )
        .where(
            GlossaryTerm.id != term_id,
            GlossaryTerm.status == "published",
            or_(
                GlossaryTerm.id.in_(manual) if manual else false(),
                outgoing,
                incoming,
                GlossaryTerm.tag_keys.overlap(list(tag_map)) if tags else false(),
            ),
        )
        .execution_options(yield_per=32)
    )
    if language != "*":
        statement = statement.where(GlossaryTerm.language.in_((language, "*")))

    chosen: dict[UUID, RelatedTerm] = {}
    automatic: list[Candidate] = []
    frequencies: Counter[str] = Counter()
    async for row, check_outgoing, prose in await session.stream(statement):
        shared = [name for key, name in tag_map.items() if key in row.tag_keys]
        frequencies.update(shared)
        if row.id in hidden:
            continue
        reasons: list[RelationReason] = []
        if row.id in manual:
            reasons.append("manual")
        hits = term_hits(row, source) if check_outgoing else []
        if hits:
            reasons.append("outgoing")
        if (
            prose
            and not any(
                choice["target_id"] == str(term_id) and choice["mode"] == "exclude"
                for choice in row.relations
            )
            and evaluate_rules(prose, rules)
        ):
            reasons.append("incoming")
        if shared:
            reasons.append("tags")
        if not reasons:
            continue
        item = RelatedTerm(
            id=row.id,
            slug=row.slug,
            title=row.title,
            language=row.language,
            summary=row.summary,
            source="manual" if "manual" in reasons else "auto",
            reasons=reasons,
            shared_tags=shared,
        )
        if item.source == "manual":
            chosen[row.id] = item
        else:
            position = min(
                ((hit.start, -hit.priority, -len(hit.text)) for hit in hits),
                default=(0, 0, 0),
            )
            automatic.append(Candidate(item, position))

    result.terms = [chosen[target] for target in manual if target in chosen]
    automatic.sort(key=lambda candidate: candidate.rank(frequencies))
    result.terms.extend(candidate.item for candidate in automatic[: options.max_matches_per_page])
    return result


async def related_terms(
    session: AsyncSession, term_id: UUID, language: str | None
) -> TermRelations:
    row = await session.scalar(
        select(GlossaryTerm)
        .where(GlossaryTerm.id == term_id)
        .options(
            load_only(
                GlossaryTerm.id,
                GlossaryTerm.language,
                GlossaryTerm.status,
                GlossaryTerm.prose,
                GlossaryTerm.prose_keys,
                GlossaryTerm.pattern_keys,
                GlossaryTerm.title,
                GlossaryTerm.aliases,
                GlossaryTerm.auto_match_title,
                GlossaryTerm.match_rules,
                GlossaryTerm.tags,
                GlossaryTerm.relations,
            )
        )
    )
    if not row or row.status != "published" or (language and row.language not in (language, "*")):
        raise AuthFailure(404, 40436, "术语不存在")
    return await resolve(
        session,
        row.id,
        language or row.language,
        source=row.prose,
        source_keys=row.prose_keys,
        keys=row.pattern_keys,
        rules=term_rules(row),
        tags=row.tags,
        choices=row.relations,
    )


async def preview_related_terms(
    session: AsyncSession, payload: TermRelationPreview
) -> TermRelations:
    # The editor applies its unsaved manual choices locally and needs to see hidden suggestions.
    source = term_source([block.model_dump(mode="json") for block in payload.body], payload.summary)
    return await resolve(
        session,
        payload.term_id,
        payload.language,
        source=source,
        source_keys=prose_keys(source),
        keys=pattern_keys(
            payload.title,
            payload.aliases,
            payload.auto_match_title,
            [rule.model_dump() for rule in payload.match_rules or []],
        ),
        rules=configured_rules(
            payload.title,
            payload.aliases,
            payload.auto_match_title,
            payload.match_rules,
        ),
        tags=payload.tags or [],
        choices=[],
    )
