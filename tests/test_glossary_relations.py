import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config

from app.core.config import PROJECT_ROOT, Settings
from app.core.database import Database
from app.modules.auth.models import User
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings
from app.modules.maintenance.glossary_schemas import GlossaryRelation
from app.modules.maintenance.glossary_terms import create_term
from app.modules.maintenance.records import glossary_record
from app.plugins.glossary.models import GlossaryTerm
from app.plugins.glossary.relations import preview_related_terms, related_terms
from app.plugins.glossary.schemas import (
    GlossaryBlock,
    GlossaryCreate,
    GlossaryFields,
    GlossaryUpdate,
    TermRelationPreview,
)
from app.plugins.glossary.service import update_term


def test_glossary_relation_lifecycle(disposable_postgres: str, test_settings: Settings) -> None:
    config = Config(str(PROJECT_ROOT / "migrations" / "alembic.ini"))
    config.attributes["settings"] = Settings.model_validate(
        {**test_settings.model_dump(), "database": {"url": disposable_postgres}}
    )
    command.upgrade(config, "head")

    async def exercise() -> None:
        db = Database(disposable_postgres)
        try:
            assert await db.schema_is_current()
            async with db.session() as session, session.begin():
                now = datetime.now(UTC)
                user = User(
                    username="author",
                    display_name="Author",
                    password_hash="unused",
                    created_at=now,
                    role="admin",
                )
                session.add(user)
                await session.flush()
                actor = Actor.browser(user)

                def term(
                    title: str, language: str = "*", status: str = "published"
                ) -> GlossaryTerm:
                    row = GlossaryTerm(
                        id=uuid4(),
                        language=language,
                        slug=title,
                        title=title,
                        status=status,
                        summary="",
                        created_by=user.id,
                        updated_by=user.id,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(row)
                    return row

                manual, excluded, automatic = term("主动"), term("排除项"), term("星河", "zh-CN")
                automatic.aliases = ["银河"]
                term("Draft", status="draft")
                term("English", "en")
                term("脚本")
                term("链接")
                term("示例")
                await session.flush()
                identity = uuid4()
                body = [
                    GlossaryBlock(
                        id=uuid4(),
                        content="本人、银河、排除项、主动、银河、Draft、English、"
                        "<script>脚本</script>、[链接](/url)、<code>示例</code>",
                    )
                ]
                preview = await preview_related_terms(
                    session, TermRelationPreview(term_id=identity, language="zh-CN", body=body)
                )
                assert [item.id for item in preview.terms] == [automatic.id, excluded.id, manual.id]
                fields = GlossaryFields(
                    language="zh-CN",
                    slug="本人",
                    title="本人",
                    body=body,
                    status="published",
                    relations=[
                        GlossaryRelation(target_id=manual.id, mode="include"),
                        GlossaryRelation(target_id=excluded.id, mode="exclude"),
                    ],
                )
                payload = GlossaryCreate(operation_id=uuid4(), term_id=identity, fields=fields)
                result = await create_term(session, actor, payload)
                assert result.relations == fields.relations
                assert (await create_term(session, actor, payload)).revision == 1
                row = await session.get(GlossaryTerm, identity)
                assert row and glossary_record(row).relations == result.relations
                manual.slug = "改名"
                manual.body = [{"id": str(uuid4()), "content": "本人"}]
                await session.flush()
                visible = await related_terms(session, identity, "zh-CN")
                assert [(item.slug, item.source) for item in visible.terms] == [
                    ("改名", "manual"),
                    ("星河", "auto"),
                ]
                assert [
                    item.id for item in (await related_terms(session, manual.id, "zh-CN")).terms
                ] == [identity]
                with pytest.raises(AuthFailure):
                    await related_terms(session, identity, "en")

                fields.relations = [GlossaryRelation(target_id=identity, mode="include")]
                with pytest.raises(AuthFailure):
                    await update_term(
                        session,
                        actor,
                        identity,
                        GlossaryUpdate(operation_id=uuid4(), expected_revision=1, fields=fields),
                    )
                fields.relations = None
                fields.body = []
                fields.summary = "银河"
                saved = await update_term(
                    session,
                    actor,
                    identity,
                    GlossaryUpdate(operation_id=uuid4(), expected_revision=1, fields=fields),
                )
                assert saved.relations == result.relations
                manual.status = "archived"
                await session.flush()
                assert [
                    item.id for item in (await related_terms(session, identity, "zh-CN")).terms
                ] == [automatic.id]

                settings = await session.get(SiteSettings, 1)
                if settings is None:
                    settings = SiteSettings(id=1, data={})
                    session.add(settings)
                settings.data = {"site": {"glossary": {"auto_match": False}}}
                manual.status = "published"
                await session.flush()
                assert [
                    item.id for item in (await related_terms(session, identity, "zh-CN")).terms
                ] == [manual.id]
                fields.relations = []
                await update_term(
                    session,
                    actor,
                    identity,
                    GlossaryUpdate(operation_id=uuid4(), expected_revision=2, fields=fields),
                )
                assert not (await related_terms(session, identity, "zh-CN")).terms
                row.status = "draft"
                with pytest.raises(AuthFailure):
                    await related_terms(session, identity, "zh-CN")
        finally:
            await db.close()

    asyncio.run(exercise())
    command.downgrade(config, "0073_auth_delivery_sync_cache")
    command.upgrade(config, "head")
