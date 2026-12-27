"""One-hop article recommendations backed by the public prose and link index."""

from urllib.parse import urlsplit
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import case, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.auth.service import AuthFailure
from app.modules.content.models import Content, ContentTaxonomy, SiteSettings, Taxonomy
from app.modules.maintenance.glossary_models import GlossaryArticleSource, article_conditions
from app.modules.maintenance.glossary_prose import pattern_keys
from app.modules.maintenance.glossary_schemas import GlossaryLanguage
from app.modules.maintenance.glossary_tags import tag_key
from app.modules.maintenance.glossary_terms import alias_key
from app.modules.settings.node_registry import read_directory
from app.modules.settings.schemas import GlossaryPreferences

from .content_matching import configured_rules
from .matching import evaluate_rules
from .models import GlossaryTerm
from .schemas import ArticlePreview, ArticleReason, RelatedArticle, TermArticles

_LANGUAGE = TypeAdapter(GlossaryLanguage)


async def article_search(session: AsyncSession, language: str, search: str) -> list[RelatedArticle]:
    query = (
        select(Content.id, Content.title, Content.path, Content.language)
        .where(
            *article_conditions(language),
            or_(
                Content.title.icontains(search, autoescape=True),
                Content.path.icontains(search, autoescape=True),
            ),
        )
        .order_by(Content.published_at.desc(), Content.id)
        .limit(12)
    )
    return [
        RelatedArticle(
            id=identity, title=title, path=path, language=locale, reasons=[], shared_tags=[]
        )
        for identity, title, path, locale in await session.execute(query)
    ]


async def preview_articles(
    session: AsyncSession,
    payload: ArticlePreview,
    config: Settings | None = None,
    *,
    public: bool = False,
) -> TermArticles:
    settings = await session.get(SiteSettings, 1)
    site = settings.data.get("site", {}) if settings else {}
    options = GlossaryPreferences.model_validate(site.get("glossary", {}))
    choices = payload.article_relations or []
    manual = [edge.target_id for edge in choices if edge.mode == "include"]
    excluded = {edge.target_id for edge in choices if edge.mode == "exclude"}
    search = payload.search.strip()
    result = TermArticles(
        term_id=payload.term_id,
        articles=[],
        excluded=[],
        candidates=await article_search(session, payload.language, search)
        if search and not public
        else [],
    )
    rules = configured_rules(
        payload.title, payload.aliases, payload.auto_match_title, payload.match_rules
    )
    keys = (
        pattern_keys(
            payload.title,
            payload.aliases,
            payload.auto_match_title,
            [rule.model_dump() for rule in payload.match_rules or []],
        )
        if options.auto_match
        else []
    )
    links: list[str] = []
    if payload.slug:
        slug = alias_key(payload.slug)
        links.append(f"/{slug}")
        if config:
            directory = await read_directory(session, config)
            links.extend(
                f"{urlsplit(node.base_url).netloc.lower()}/{slug}"
                for node in directory.entries.values()
                if node.enabled and node.base_url
            )

    # Use live taxonomy memberships. A tag rename or retirement never needs a prose rebuild.
    tags = {tag_key(name): name for name in payload.tags or []}
    matching_tags: dict[UUID, str] = {}
    if tags:
        query = select(Taxonomy.id, Taxonomy.name).where(
            Taxonomy.kind == "tag", Taxonomy.retired.is_(False)
        )
        matching_tags = {
            identity: tags[key]
            for identity, name in await session.execute(query)
            if (key := tag_key(name)) in tags
        }
    if not (choices or keys or links or matching_tags):
        return result

    mention = GlossaryArticleSource.prose_keys.overlap(keys) if keys else false()
    linked = GlossaryArticleSource.links.overlap(links) if links else false()
    shared = (
        select(ContentTaxonomy.content_id, func.array_agg(ContentTaxonomy.taxonomy_id).label("ids"))
        .where(ContentTaxonomy.taxonomy_id.in_(matching_tags))
        .group_by(ContentTaxonomy.content_id)
        .subquery()
    )
    # Keep the GIN predicates on the index alone. Combining the tag join with an
    # OR here would force PostgreSQL to scan every article even for a rare term.
    candidate_ids = (
        select(GlossaryArticleSource.content_id)
        .where(
            or_(
                GlossaryArticleSource.content_id.in_([edge.target_id for edge in choices]),
                linked,
                mention,
            )
        )
        .union(select(shared.c.content_id))
    )
    query_articles = (
        select(
            Content.id,
            Content.title,
            Content.path,
            Content.language,
            linked,
            case((mention, GlossaryArticleSource.prose), else_=""),
            shared.c.ids,
        )
        .join(GlossaryArticleSource, GlossaryArticleSource.content_id == Content.id)
        .outerjoin(shared, shared.c.content_id == Content.id)
        .where(
            *article_conditions(payload.language),
            Content.id.in_(candidate_ids),
        )
        .order_by(Content.published_at.desc(), Content.id)
        .execution_options(yield_per=32)
    )
    automatic: list[RelatedArticle] = []
    chosen: dict[UUID, RelatedArticle] = {}
    async for identity, title, path, locale, link, prose, ids in await session.stream(
        query_articles
    ):
        names = {matching_tags[key] for key in ids or []}
        reasons: list[ArticleReason] = []
        if identity in manual:
            reasons.append("manual")
        if link:
            reasons.append("link")
        if prose and evaluate_rules(prose, rules):
            reasons.append("mention")
        if names:
            reasons.append("tags")
        item = RelatedArticle(
            id=identity,
            title=title,
            path=path,
            language=locale,
            reasons=reasons,
            shared_tags=[name for name in tags.values() if name in names],
        )
        if identity in excluded:
            if not public:
                result.excluded.append(item)
        elif identity in manual:
            chosen[identity] = item
        elif reasons:
            automatic.append(item)
    # Stable sort keeps newest first on equal relevance, while preserving editor order.
    automatic.sort(
        key=lambda item: (
            "link" not in item.reasons,
            "mention" not in item.reasons,
            -len(item.shared_tags),
        )
    )
    result.articles = [chosen[target] for target in manual if target in chosen]
    result.articles.extend(automatic[: options.max_matches_per_page])
    return result


async def related_articles(
    session: AsyncSession, term_id: UUID, language: str | None, config: Settings | None = None
) -> TermArticles:
    if language:
        try:
            language = _LANGUAGE.validate_python(language)
        except ValidationError as exc:
            raise AuthFailure(404, 40436, "术语不存在") from exc
    term = await session.get(GlossaryTerm, term_id)
    if (
        not term
        or term.status != "published"
        or (language and term.language not in (language, "*"))
    ):
        raise AuthFailure(404, 40436, "术语不存在")
    payload = ArticlePreview.model_validate(
        {
            "term_id": term_id,
            "language": language or term.language,
            "slug": term.slug,
            "title": term.title,
            "aliases": term.aliases,
            "auto_match_title": term.auto_match_title,
            "match_rules": term.match_rules,
            "tags": term.tags,
            "article_relations": term.article_relations,
        }
    )
    return await preview_articles(session, payload, config, public=True)
