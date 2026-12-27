"""Regression coverage for article indexing, authorization, and editor overrides."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import insert, select

from app.core.config import PROJECT_ROOT, Settings
from app.core.database import Database
from app.modules.auth.models import User
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.content.models import Content, Taxonomy
from app.modules.maintenance.glossary_models import GlossaryArticleSource, GlossaryTerm
from app.modules.maintenance.glossary_prose import term_links
from app.modules.maintenance.glossary_schemas import GlossaryRelation
from app.modules.maintenance.glossary_terms import checked_article_relations, create_term
from app.modules.maintenance.records import glossary_record
from app.plugins.glossary.articles import preview_articles, related_articles
from app.plugins.glossary.schemas import (
    ArticlePreview,
    GlossaryCreate,
    GlossaryFields,
    GlossaryUpdate,
)
from app.plugins.glossary.service import update_term


def test_glossary_links_ignore_non_prose_and_decode_once() -> None:
    links = term_links(
        [
            {
                "content": """
        <a href="/glossary/%E6%98%9F%E6%B2%B3?foo=2#x">链接</a>
        [read](/en/glossary/Example/)
        [offsite](https://other.test/glossary/Star)
        <pre><a href="/glossary/code">Code</a></pre>
        ![hidden](/glossary/image) <!-- [text](/glossary/hidden) -->
        {{< glossary-popup >}}[skip](/glossary/private){{< /glossary-popup >}}
    """
            }
        ]
    )
    assert links == ["/example", "/星河", "other.test/star"]
    assert "article_relations" not in GlossaryFields(slug="a", title="A", body=[]).model_dump()


def test_index_backfill_and_live_article_changes(
    disposable_postgres: str, test_settings: Settings
) -> None:
    config = Config(str(PROJECT_ROOT / "migrations" / "alembic.ini"))
    config.attributes["settings"] = Settings.model_validate(
        {**test_settings.model_dump(), "database": {"url": disposable_postgres}}
    )
    command.upgrade(config, "0075_glossary_tags")
    now = datetime.now(UTC)

    def article(title: str, body: str = "星河") -> dict[str, object]:
        return dict(
            id=uuid4(),
            title=title,
            path=f"/articles/{title}",
            author="author",
            kind="article",
            published_at=now,
            updated_at=now,
            content=[{"content": body}],
        )

    async def seed() -> None:
        db = Database(disposable_postgres)
        try:
            async with db.session() as session, session.begin():
                await session.execute(
                    insert(Content),
                    [
                        *[article(str(i), "正文") for i in range(33)],
                        article("历史文章", "[链接](/glossary/星河)"),
                        dict(article("历史私密"), visibility="password"),
                    ],
                )
        finally:
            await db.close()

    async def exercise() -> None:
        db = Database(disposable_postgres)
        try:
            async with db.session() as session, session.begin():
                assert (
                    len(list(await session.scalars(select(GlossaryArticleSource.content_id)))) == 34
                )
                author = User(
                    username="author",
                    display_name="Author",
                    password_hash="unused",
                    created_at=now,
                    role="admin",
                )
                manual = Content(**article("指定", "正文"))
                excluded = Content(**article("排除"))
                mentioned = Content(**article("别名", "仰望银河"))
                tag = Taxonomy(kind="tag", slug="stars", name="ＳＴＡＲ")
                tagged = Content(**article("标签", "正文"), taxonomies=[tag])
                private = Content(**article("私密"), visibility="password")
                session.add_all(
                    [
                        author,
                        manual,
                        excluded,
                        mentioned,
                        tagged,
                        private,
                        Content(**article("纯代码", "<code>星河</code>")),
                        Content(**article("草稿"), publication_status="draft"),
                        Content(**article("隐藏"), visibility="unlisted"),
                        Content(**article("英语"), language="en"),
                        Content(**article("验证码"), captcha_read_required=True),
                        Content(**dict(article("说说"), kind="shuoshuo")),
                        Content(**article("其他站点", "[星河](https://other.test/glossary/星河)")),
                    ]
                )
                await session.flush()
                actor = Actor.browser(author)
                fields = GlossaryFields(
                    title="星河",
                    slug="星河",
                    aliases=["银河"],
                    language="zh-CN",
                    status="published",
                    tags=["Star"],
                    body=[],
                    article_relations=[
                        GlossaryRelation(target_id=manual.id, mode="include"),
                        GlossaryRelation(target_id=excluded.id, mode="exclude"),
                    ],
                )
                identity = uuid4()
                result = await create_term(
                    session,
                    actor,
                    GlossaryCreate(operation_id=uuid4(), term_id=identity, fields=fields),
                )
                term = await session.get(GlossaryTerm, identity)
                assert term and glossary_record(term).article_relations == result.article_relations
                data = await related_articles(session, identity, "zh-CN", test_settings)
                assert not data.excluded and not data.candidates
                assert [(item.title, item.reasons) for item in data.articles] == [
                    ("指定", ["manual"]),
                    ("历史文章", ["link"]),
                    ("别名", ["mention"]),
                    ("标签", ["tags"]),
                ]
                preview = await preview_articles(
                    session,
                    ArticlePreview(
                        term_id=identity,
                        title="星河",
                        language="zh-CN",
                        article_relations=fields.article_relations,
                        search="指定",
                    ),
                )
                assert [item.title for item in preview.candidates] == ["指定"]
                assert [item.title for item in preview.excluded] == ["排除"]
                with pytest.raises(AuthFailure):
                    await checked_article_relations(
                        session,
                        fields.model_copy(
                            update={
                                "article_relations": [
                                    GlossaryRelation(target_id=private.id, mode="include")
                                ]
                            }
                        ),
                    )
                with pytest.raises(AuthFailure):
                    await related_articles(session, identity, "en")
                manual.visibility = "authenticated"
                tag.retired = True
                mentioned.content = [{"content": "修改后"}]
                private.visibility = "public"
                await session.flush()
                assert [
                    item.title
                    for item in (await related_articles(session, identity, "zh-CN")).articles
                ] == ["历史文章", "私密"]
                fields.article_relations = None
                saved = await update_term(
                    session,
                    actor,
                    identity,
                    GlossaryUpdate(operation_id=uuid4(), expected_revision=1, fields=fields),
                )
                assert saved.article_relations == result.article_relations
                fields.article_relations = []
                cleared = await update_term(
                    session,
                    actor,
                    identity,
                    GlossaryUpdate(operation_id=uuid4(), expected_revision=2, fields=fields),
                )
                assert not cleared.article_relations
        finally:
            await db.close()

    asyncio.run(seed())
    command.upgrade(config, "head")
    asyncio.run(exercise())
    command.downgrade(config, "0075_glossary_tags")
    command.upgrade(config, "head")
