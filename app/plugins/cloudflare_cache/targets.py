"""Search only public snapshots. Never load draft bodies or editor settings."""

from typing import Literal

from pydantic import Field
from sqlalchemy import func, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import SelectBase

from app.modules.content.models import Content
from app.modules.content.repository import public_conditions
from app.modules.maintenance.glossary_models import GlossaryTerm
from app.modules.pages.models import ManagedPage
from app.modules.settings.languages import language_catalog
from app.plugin_sdk import PublicModel


class Search(PublicModel):
    kind: Literal["article", "page", "shuoshuo", "glossary"]
    query: str = Field(default="", max_length=120)
    offset: int = Field(default=0, ge=0, le=100000)


class Target(PublicModel):
    title: str
    path: str


class Results(PublicModel):
    items: list[Target]
    more: bool


async def search(session: AsyncSession, payload: Search) -> Results:
    langs = await language_catalog(session)
    prefixes = {x.code: x.prefix for x in langs.languages if x.enabled}
    source: SelectBase
    if payload.kind == "glossary":
        term = GlossaryTerm
        source = select(
            term.title,
            (literal("/glossary/") + term.slug).label("path"),
            term.language,
            term.updated_at,
        ).where(term.status == "published")
    else:
        content = select(Content.title, Content.path, Content.language, Content.updated_at).where(
            *public_conditions(), Content.kind == payload.kind, Content.published_at <= func.now()
        )
        if payload.kind == "page":
            page = ManagedPage.published
            pages = select(
                page["title"].astext,
                page["path"].astext,
                ManagedPage.language,
                ManagedPage.updated_at,
            ).where(
                ManagedPage.deleted_at.is_(None),
                page["path"].astext.is_not(None),
                func.coalesce(page["access"].astext, "public") == "public",
            )
            source = union_all(content, pages)
        else:
            source = content
    targets = source.subquery().c
    query = payload.query.strip()
    stmt = select(targets.title, targets.path, targets.language).where(
        or_(targets.language.is_(None), targets.language.in_(prefixes.keys()))
    )
    if query:
        stmt = stmt.where(
            or_(
                targets.title.icontains(query, autoescape=True),
                targets.path.icontains(query, autoescape=True),
            )
        )
    rows = (
        await session.execute(
            stmt.order_by(targets.updated_at.desc(), targets.path, targets.language)
            .offset(payload.offset)
            .limit(21)
        )
    ).all()
    return Results(
        items=[
            Target(title=title or path, path=prefixes.get(language, "") + path)
            for title, path, language in rows[:20]
        ],
        more=len(rows) > 20,
    )
