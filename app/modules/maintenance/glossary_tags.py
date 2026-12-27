"""Tag names belong to glossary terms, independently of article taxonomies."""

import unicodedata

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


def normalize_tag(raw: str) -> str:
    name = " ".join(unicodedata.normalize("NFKC", raw).split())
    if not name or len(name) > 80 or any(unicodedata.category(c) == "Cc" for c in name):
        raise ValueError("术语标签为 1 至 80 个可见字符")
    return name


def tag_key(raw: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", raw).split()).casefold()


def normalize_tags(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    unique: dict[str, str] = {}
    for raw in values:
        name = normalize_tag(raw)
        unique.setdefault(tag_key(name), name)
    return list(unique.values())


async def tag_counts(
    session: AsyncSession,
    *,
    language: str | None = None,
    limit: int | None = None,
    public_only: bool = False,
) -> list[tuple[str, int]]:
    from .glossary_models import GlossaryTerm

    # Parallel unnest keeps each display name paired with its canonical key.
    terms = select(
        func.unnest(GlossaryTerm.tag_keys).label("key"),
        func.unnest(GlossaryTerm.tags).label("name"),
    ).where(
        GlossaryTerm.status == "published" if public_only else GlossaryTerm.status != "archived"
    )
    if language and language != "*":
        terms = terms.where(GlossaryTerm.language.in_((language, "*")))
    pairs = terms.subquery()
    statement = (
        select(func.min(pairs.c.name), func.count())
        .group_by(pairs.c.key)
        .order_by(func.count().desc(), pairs.c.key)
        .limit(limit)
    )
    return [(name, count) for name, count in await session.execute(statement)]
