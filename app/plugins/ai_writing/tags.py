"""Keep private names, aliases and the editor's selection out of the provider prompt."""

import json
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.content.editor_schema import EditorSettings
from app.modules.content.models import Content, ContentTaxonomy, Taxonomy
from app.modules.content.repository import public_conditions
from app.modules.content.taxonomy_names import TermDirectory
from app.modules.maintenance.glossary_models import GlossaryTerm
from app.modules.maintenance.glossary_tags import normalize_tag, tag_counts, tag_key
from app.plugin_sdk import PublicModel

from .schemas import (
    MAX_EXISTING_TAGS,
    MAX_SUGGESTED_TAGS,
    AiTagRecommendations,
    GenerateAiText,
)
from .transport import ProviderError

POPULAR_LIMIT = 50


class ProviderTags(PublicModel):
    existing: list[str]
    suggested: list[str]


@dataclass(frozen=True)
class TagCandidates:
    glossary: bool
    popular: list[str]
    # Only public names can resolve to a display value. None reserves a hidden or retired key.
    known: Mapping[str, str | None]
    selected: set[str]
    free_slots: int

    def source(self, material: str) -> str:
        return json.dumps({"材料": material, "候选标签": self.popular}, ensure_ascii=False)

    def recommendations(self, raw: str) -> AiTagRecommendations:
        try:
            tags = ProviderTags.model_validate_json(raw)
        except ValidationError:
            raise ProviderError("invalid_output") from None
        existing: list[str] = []
        suggested: list[str] = []
        seen = self.selected.copy()
        for require_popular, values in ((True, tags.existing), (False, tags.suggested)):
            for value in values:
                try:
                    name = (
                        normalize_tag(value)
                        if self.glossary
                        else EditorSettings(tags=[value]).tags[0]
                    )
                except ValueError:
                    continue
                key = name.casefold()
                canonical = self.known.get(key)
                if canonical is not None:
                    if require_popular and canonical not in self.popular:
                        continue
                    name = canonical
                    target = existing
                elif require_popular or key in self.known:
                    continue
                else:
                    if "://" in name or any(c in name for c in "<>,，"):
                        continue
                    target = suggested
                if name.casefold() in seen:
                    continue
                seen.add(name.casefold())
                target.append(name)
        existing = existing[: min(self.free_slots, MAX_EXISTING_TAGS)]
        return AiTagRecommendations(
            existing=existing,
            suggested=suggested[: min(self.free_slots - len(existing), MAX_SUGGESTED_TAGS)],
        )


async def article_tags(session: AsyncSession) -> tuple[list[str], dict[str, str | None]]:
    # Rank all active article tags before truncation. The editor catalog is capped by name.
    count = func.count(func.distinct(func.coalesce(Content.translation_group_id, Content.id)))
    statement = (
        select(Taxonomy.id, Taxonomy.name)
        .join(ContentTaxonomy, ContentTaxonomy.taxonomy_id == Taxonomy.id)
        .join(Content, Content.id == ContentTaxonomy.content_id)
        .where(
            *public_conditions(),
            Content.kind == "article",
            Taxonomy.kind == "tag",
            Taxonomy.source_id.is_(None),
            Taxonomy.retired.is_(False),
            func.length(Taxonomy.name).between(1, 60),
        )
        .group_by(Taxonomy.id)
        .order_by(count.desc(), Taxonomy.name, Taxonomy.id)
    )
    public = dict((await session.execute(statement)).all())
    directory = await TermDirectory.load(session)
    known = {
        key: public.get(identity) if identity else None
        for (kind, key), identity in directory.names.items()
        if kind == "tag"
    }
    for row in directory.terms.values():
        if row.kind == "tag" and row.retired:
            known.setdefault(row.name.casefold(), None)
    return list(public.values()), known


async def tag_candidates(session: AsyncSession, payload: GenerateAiText) -> TagCandidates:
    glossary = payload.scene == "glossary.edit"
    known: dict[str, str | None]
    if glossary:
        counts = await tag_counts(session, language=payload.language, public_only=True)
        names = [name for name, _ in counts]
        reserved = await session.scalars(select(func.unnest(GlossaryTerm.tag_keys)).distinct())
        known = dict.fromkeys(reserved)
        known.update({tag_key(name): name for name in names})
    else:
        names, known = await article_tags(session)
    selected = set()
    for name in payload.selected_tags:
        key = name.casefold()  # GenerateAiText already applied the scene's name normalization.
        selected.add((known.get(key) or name).casefold())
    return TagCandidates(
        glossary=glossary,
        popular=[name for name in names if name.casefold() not in selected][:POPULAR_LIMIT],
        known=known,
        selected=selected,
        free_slots=(20 if glossary else 30) - len(payload.selected_tags),
    )
