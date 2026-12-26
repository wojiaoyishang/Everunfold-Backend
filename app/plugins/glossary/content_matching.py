"""Glossary previews and article-scoped matches over visible prose."""

import html
import re
import unicodedata
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.content.component_document import ComponentDocument
from app.modules.content.models import Content
from app.modules.content.repository import presentation_conditions, public_conditions
from app.modules.maintenance.glossary_terms import alias_key, resolved_media, row_feature_media_id
from app.modules.shortcodes.prose import without_glossary_popups
from app.modules.shortcodes.regions import without_region_markers

from .matching import MatchRule, TextHit, evaluate_rules
from .models import GlossaryTerm
from .public_terms import public_item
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


CODE_FENCE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~")
HTML_NON_PROSE = re.compile(r"<(code|pre|script|style|template)\b[^>]*>.*?</\1\s*>", re.I | re.S)
INLINE_CODE = re.compile(r"`[^`\n]+`")


HTML_COMMENT = re.compile(r"<!--[\s\S]*?-->")
HTML_LINK = re.compile(r"<a\b[^>]*>[\s\S]*?</a>", re.IGNORECASE)


MARKDOWN_LINK = re.compile(r"!?\[[^\]]*\]\([^)]*\)")
HTML_TAG = re.compile(r"<[^>]+>")


def searchable_source(blocks: list[dict[str, object]]) -> str:
    """Only visible prose participates; code, markup and authored links are excluded."""
    pieces: list[str] = []
    for block in blocks:
        source = without_region_markers(str(block.get("content", "")))
        source = CODE_FENCE.sub(" ", source)
        source = INLINE_CODE.sub(" ", source)
        source = HTML_COMMENT.sub(" ", source)
        source = HTML_NON_PROSE.sub(" ", source)
        source = HTML_LINK.sub(" ", source)
        source = MARKDOWN_LINK.sub(" ", source)
        source = without_glossary_popups(source)
        source = HTML_TAG.sub(" ", source)
        pieces.append(html.unescape(source))
    return unicodedata.normalize("NFKC", "\n".join(pieces))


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
    return await article_matches(session, content, config)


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


def term_hits(row: GlossaryTerm, source: str) -> list[TextHit]:
    rules = configured_rules(
        row.title,
        row.aliases,
        row.auto_match_title,
        [GlossaryMatchRule.model_validate(raw) for raw in row.match_rules]
        if row.match_rules is not None
        else None,
    )
    return evaluate_rules(source, rules)


async def article_matches(
    session: AsyncSession, content: Content, config: Settings | None
) -> ContentGlossaryMatches:
    blocks = content.content
    if content.component_document is not None:
        document = ComponentDocument.model_validate(content.component_document)
        blocks = [{"content": document.text()}]
    source = searchable_source(blocks)
    rows = (
        await session.scalars(
            select(GlossaryTerm).where(
                GlossaryTerm.status == "published",
                or_(
                    GlossaryTerm.language == content.language,
                    GlossaryTerm.language == "*",
                ),
            )
        )
    ).all()
    matches: list[PublicGlossaryMatch] = []
    latest = datetime(1970, 1, 1, tzinfo=UTC)
    for row in rows:
        visible = term_hits(row, source)
        if not visible:
            continue
        feature_media_id = row_feature_media_id(row)
        media = await resolved_media(
            session,
            config,
            row.body,
            strict=False,
            feature_media_id=feature_media_id,
        )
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
