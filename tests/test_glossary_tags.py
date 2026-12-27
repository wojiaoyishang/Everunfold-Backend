"""Public and editorial relation ranking, indexed lookup, and migration compatibility."""

import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import select, text

from app.core.config import PROJECT_ROOT, Settings
from app.core.database import Database
from app.modules.auth.models import User
from app.modules.auth.permissions import Actor
from app.modules.maintenance.glossary_models import GlossaryTerm
from app.modules.maintenance.glossary_schemas import GlossaryRelation
from app.modules.maintenance.glossary_tags import tag_counts
from app.modules.maintenance.glossary_terms import create_term
from app.modules.maintenance.records import glossary_record
from app.plugins.glossary.public_terms import public_index, public_term
from app.plugins.glossary.relations import preview_related_terms, related_terms
from app.plugins.glossary.schemas import (
    GlossaryBlock,
    GlossaryCreate,
    GlossaryFields,
    GlossaryMatchRule,
    GlossaryQuery,
    GlossaryUpdate,
    TermRelationPreview,
)
from app.plugins.glossary.service import list_terms, update_term


def test_tag_validation_and_old_operation_replay_shape() -> None:
    term = GlossaryFields(slug="term", title="标题", body=[])
    assert "tags" not in term.model_dump(mode="json")
    for invalid in ([" "], ["无效\x00"], ["a" * 81], [str(i) for i in range(21)]):
        with pytest.raises(ValidationError):
            GlossaryFields(slug="term", title="标题", body=[], tags=invalid)


def migration_config(url: str, test_settings: Settings) -> Config:
    config = Config(str(PROJECT_ROOT / "migrations" / "alembic.ini"))
    config.attributes["settings"] = Settings.model_validate(
        {**test_settings.model_dump(), "database": {"url": url}}
    )
    return config


def test_tag_ranking_and_live_edits(disposable_postgres: str, test_settings: Settings) -> None:
    command.upgrade(migration_config(disposable_postgres, test_settings), "head")

    async def exercise() -> None:
        db = Database(disposable_postgres)
        try:
            async with db.session() as session, session.begin():
                now = datetime.now(UTC)
                author = User(
                    username="author",
                    display_name="Author",
                    password_hash="unused",
                    created_at=now,
                    role="admin",
                )
                session.add(author)
                await session.flush()
                actor = Actor.browser(author)

                def other(
                    title: str,
                    content: str = "",
                    *tags: str,
                    language: str = "*",
                    status: str = "published",
                ) -> GlossaryTerm:
                    row = GlossaryTerm(
                        id=uuid4(),
                        title=title,
                        slug=title,
                        language=language,
                        status=status,
                        summary=content,
                        body=[],
                        tags=list(tags),
                        created_by=author.id,
                        updated_by=author.id,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(row)
                    return row

                manual = other("指定", "银河", "common")
                hidden = other("隐藏", "银河", "Common")
                other("互引", "星河")
                other("单向")
                incoming = other("反向", "银河")
                other("多重", "", "Common", "宇宙")
                other("稀有", "", "宇宙")
                other("常规", "", "common")
                other("标签草稿", "星河", "秘密", status="draft")
                other("英语", "星河", "宇宙", language="en")
                other("已归档", "星河", "已归档", status="archived")
                other("忽略代码", "<pre>星河</pre> [银河](https://example.org)")
                other("正则", "编号35")
                await session.flush()

                identity = uuid4()
                fields = GlossaryFields(
                    title="星河",
                    slug="star",
                    aliases=["银河"],
                    language="zh-CN",
                    status="published",
                    tags=[" Ｃommon ", "COMMON", " 宇宙 "],
                    body=[GlossaryBlock(id=uuid4(), content="单向，互引，指定，隐藏")],
                    relations=[
                        GlossaryRelation(target_id=manual.id, mode="include"),
                        GlossaryRelation(target_id=hidden.id, mode="exclude"),
                    ],
                )
                result = await create_term(
                    session,
                    actor,
                    GlossaryCreate(operation_id=uuid4(), term_id=identity, fields=fields),
                )
                assert result.tags == ["Common", "宇宙"]
                row = await session.get(GlossaryTerm, identity)
                assert row and glossary_record(row).tags == result.tags
                assert (await public_term(session, "star", "zh-CN")).tags == result.tags
                listing = await public_index(session, "zh-CN", tag="ＣＯＭＭＯＮ")
                assert {t.title for t in listing.terms} == {"星河", "多重", "常规", "指定", "隐藏"}
                admin = await list_terms(session, GlossaryQuery(tag="common", page_size=2))
                assert admin.total == 5 and len(admin.items) == 2
                assert all(t.tags for t in admin.items)
                assert admin.popular_tags == ["Common", "宇宙", "秘密"]
                assert await tag_counts(session, language="zh-CN", public_only=True) == [
                    ("Common", 5),
                    ("宇宙", 3),
                ]
                session.expire_all()
                visible = await related_terms(session, identity, "zh-CN")
                assert [item.title for item in visible.terms] == [
                    "指定",
                    "互引",
                    "单向",
                    "反向",
                    "多重",
                    "稀有",
                    "常规",
                ]
                assert visible.terms[0].reasons == ["manual", "outgoing", "incoming", "tags"]
                assert visible.terms[1].reasons == ["outgoing", "incoming"]
                assert visible.terms[4].shared_tags == ["Common", "宇宙"]
                preview = await preview_related_terms(
                    session,
                    TermRelationPreview(
                        term_id=identity,
                        title="任意",
                        language="zh-CN",
                        body=[],
                        match_rules=[GlossaryMatchRule(kind="regex", pattern="编号[0-9]{2}")],
                        tags=["宇宙"],
                    ),
                )
                assert [item.title for item in preview.terms] == ["正则", "多重", "稀有"]
                await session.refresh(incoming)
                incoming.summary = "旧称"
                await session.flush()
                assert "反向" not in [
                    t.title for t in (await related_terms(session, identity, "zh-CN")).terms
                ]
                fields.aliases = ["旧称"]
                fields.tags = None
                older = await update_term(
                    session,
                    actor,
                    identity,
                    GlossaryUpdate(
                        operation_id=uuid4(),
                        expected_revision=1,
                        fields=fields,
                    ),
                )
                assert older.tags == result.tags
                assert "反向" in [
                    t.title for t in (await related_terms(session, identity, "zh-CN")).terms
                ]
                fields.tags = []
                saved = await update_term(
                    session,
                    actor,
                    identity,
                    GlossaryUpdate(
                        operation_id=uuid4(),
                        expected_revision=2,
                        fields=fields,
                    ),
                )
                assert not saved.tags
                assert "星河" not in [
                    t.title for t in (await public_index(session, "zh-CN", tag="宇宙")).terms
                ]
        finally:
            await db.close()

    asyncio.run(exercise())


def test_migration_indexes_existing_terms(
    disposable_postgres: str, test_settings: Settings
) -> None:
    config = migration_config(disposable_postgres, test_settings)
    command.upgrade(config, "0074_glossary_relations")

    async def seed() -> None:
        db = Database(disposable_postgres)
        try:
            async with db.session() as session, session.begin():
                author = User(
                    username="author",
                    display_name="Author",
                    password_hash="unused",
                    created_at=datetime.now(UTC),
                    role="admin",
                )
                session.add(author)
                await session.flush()
                await session.execute(
                    text("""
                    INSERT INTO glossary_terms
                        (id, language, slug, title, body, summary, status, created_by, updated_by,
                         created_at, updated_at)
                    VALUES
                        (:id, '*', :title, :title, '[]', :summary, 'published', :actor, :actor,
                         now(), now())
                """),
                    [
                        {
                            "id": UUID(int=i),
                            "title": f"词条{i}",
                            "actor": author.id,
                            "summary": "引用词条65" if i == 1 else "",
                        }
                        for i in range(1, 66)
                    ],
                )
        finally:
            await db.close()

    async def inspect() -> None:
        db = Database(disposable_postgres)
        try:
            async with db.session() as session:
                terms = (await related_terms(session, UUID(int=65), "zh-CN")).terms
                assert [(item.title, item.reasons) for item in terms] == [("词条1", ["incoming"])]
                assert list(await session.scalars(select(GlossaryTerm.tags))) == [[]] * 65
        finally:
            await db.close()

    asyncio.run(seed())
    command.upgrade(config, "head")
    asyncio.run(inspect())
