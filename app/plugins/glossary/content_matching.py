"""Glossary previews and article-scoped matches over visible prose."""

import unicodedata
from datetime import UTC, datetime
from functools import lru_cache
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.content.component_document import ComponentDocument
from app.modules.content.models import Content
from app.modules.content.repository import presentation_conditions, public_conditions
from app.modules.maintenance.glossary_prose import prose_keys
from app.modules.maintenance.glossary_prose import searchable_source as searchable_source
from app.modules.maintenance.glossary_terms import alias_key, row_feature_media_id

from .matching import MatchRule, TextHit, evaluate_rules
from .models import GlossaryTerm
from .public_terms import public_item, term_media
from .schemas import (
    ContentGlossaryMatches,
    GlossaryBlock,
    GlossaryMatchedText,
    GlossaryMatchPreviewInput,
    GlossaryMatchPreviewOutput,
    GlossaryMatchRule,
    PublicGlossaryMatch,
)


def configured_rules(
    title: str,
    aliases: list[str],
    auto_match_title: bool,
    match_rules: list[GlossaryMatchRule] | None,
) -> list[MatchRule]:
    values = ([title] if auto_match_title and title else []) + aliases
    unique: dict[str, str] = {}
    for value in values:
        unique.setdefault(alias_key(value), value)
    rules = [MatchRule(kind="literal", pattern=value) for value in unique.values()]
    if match_rules is not None:
        rules.extend(
            MatchRule(
                kind=entry.kind,
                pattern=entry.pattern,
                enabled=entry.enabled,
                case_sensitive=entry.case_sensitive,
                whole_word=entry.whole_word,
                priority=entry.priority,
            )
            for entry in match_rules
        )
    return rules


def preview_matches(payload: GlossaryMatchPreviewInput) -> GlossaryMatchPreviewOutput:
    rules = configured_rules(
        payload.title,
        payload.aliases,
        payload.auto_match_title,
        payload.match_rules,
    )
    hits = evaluate_rules(unicodedata.normalize("NFKC", payload.sample), rules)
    return GlossaryMatchPreviewOutput(hits=matched_texts(hits))


def matched_texts(hits: list[TextHit]) -> list[GlossaryMatchedText]:
    return [
        GlossaryMatchedText(
            text=hit.text,
            case_sensitive=hit.case_sensitive,
            whole_word=hit.whole_word,
            priority=hit.priority,
        )
        for hit in hits
    ]


async def content_matches(
    session: AsyncSession,
    content_id: UUID,
    config: Settings | None = None,
) -> ContentGlossaryMatches:
    content = await session.scalar(
        select(Content).where(Content.id == content_id, *public_conditions())
    )
    if content is None or content.kind not in {"article", "shuoshuo"}:
        return ContentGlossaryMatches(content_id=content_id, revision="empty", terms=[])
    return await article_matches(session, content, config, public=True)


async def restricted_content_matches(
    session: AsyncSession,
    content_id: UUID,
    config: Settings | None = None,
) -> ContentGlossaryMatches:
    """Match only after the caller has fenced and verified the current read grant."""
    content = await session.scalar(
        select(Content).where(Content.id == content_id, *presentation_conditions())
    )
    if content is None or content.kind not in {"article", "shuoshuo"}:
        return ContentGlossaryMatches(content_id=content_id, revision="empty", terms=[])
    return await article_matches(session, content, config)


def term_rules(row: GlossaryTerm) -> list[MatchRule]:
    return configured_rules(
        row.title,
        row.aliases,
        row.auto_match_title,
        [GlossaryMatchRule.model_validate(raw) for raw in row.match_rules]
        if row.match_rules is not None
        else None,
    )


def term_hits(row: GlossaryTerm, source: str) -> list[TextHit]:
    return evaluate_rules(source, term_rules(row))


@lru_cache(maxsize=128)
def _public_hits(source: str, rules: tuple[MatchRule, ...]) -> tuple[TextHit, ...]:
    # Only the pure match calculation is reusable. Visibility, term metadata, and
    # media are checked afresh on every request, including cache hits.
    return tuple(evaluate_rules(source, list(rules)))


async def article_matches(
    session: AsyncSession, content: Content, config: Settings | None, *, public: bool = False
) -> ContentGlossaryMatches:
    blocks = content.content
    if content.component_document is not None:
        document = ComponentDocument.model_validate(content.component_document)
        blocks = [{"content": document.text()}]
    source = searchable_source(blocks)
    keys = prose_keys(source)
    rows = (
        await session.scalars(
            select(GlossaryTerm).where(
                GlossaryTerm.status == "published",
                GlossaryTerm.pattern_keys.overlap(keys),
                or_(
                    GlossaryTerm.language == content.language,
                    GlossaryTerm.language == "*",
                ),
            )
        )
    ).all()
    hits: list[tuple[GlossaryTerm, list[TextHit]]] = []
    for row in rows:
        rules = term_rules(row)
        if public and len(source) <= 8192 and len(rules) <= 32:
            visible = list(_public_hits(source, tuple(rules)))
        else:
            visible = evaluate_rules(source, rules)
        if visible:
            hits.append((row, visible))
    matches: list[PublicGlossaryMatch] = []
    latest = datetime(1970, 1, 1, tzinfo=UTC)
    resolved = await term_media(session, config, [row for row, _ in hits])
    for row, visible in hits:
        feature_media_id = row_feature_media_id(row)
        media = resolved[row.id]
        item = public_item(
            row,
            media.get(str(feature_media_id)) if feature_media_id else None,
        )
        matches.append(
            PublicGlossaryMatch(
                **item.model_dump(),
                body=[GlossaryBlock.model_validate(block) for block in row.body],
                media_urls=media,
                matched_texts=[hit.text for hit in visible],
                matched_patterns=matched_texts(visible),
            )
        )
        latest = max(latest, row.updated_at)
    return ContentGlossaryMatches(
        content_id=content.id,
        revision=latest.isoformat(),
        terms=matches,
    )
