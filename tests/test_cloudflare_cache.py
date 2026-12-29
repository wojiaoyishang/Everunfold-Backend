from datetime import UTC, datetime
from uuid import uuid4

import httpx2 as httpx
import pytest

from app.core.database import Base, Database
from app.modules.auth.service import AuthFailure
from app.modules.content.models import Content, SiteSettings
from app.modules.maintenance.glossary_models import GlossaryArticleSource
from app.modules.pages.models import ManagedPage, PageTemplate, PageTranslationGroup
from app.plugins.cloudflare_cache.api import diagnose
from app.plugins.cloudflare_cache.purge import Binding
from app.plugins.cloudflare_cache.targets import Search, search


@pytest.mark.anyio
@pytest.mark.parametrize("status", [200, 403])
async def test_read_only_debug(status: int) -> None:
    b = Binding(hostname="blog.example", zone="saas.example", zone_id="a" * 32)

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.host == "api.cloudflare.com"
        if request.url.path.endswith("/verify"):
            return httpx.Response(200, json={"success": True, "result": {"status": "active"}})
        return httpx.Response(
            status, json={"success": True, "result": {"name": "saas.example", "status": "active"}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await diagnose(client, b, "sample")
        assert result.zone_verified == (status == 200)
        if status == 200:
            with pytest.raises(AuthFailure):
                await diagnose(client, b.model_copy(update={"zone": "other.example"}), "sample")


@pytest.mark.anyio
async def test_public_selection(disposable_postgres: str) -> None:
    db = Database(disposable_postgres)
    tables = (
        SiteSettings,
        Content,
        GlossaryArticleSource,
        PageTemplate,
        PageTranslationGroup,
        ManagedPage,
    )
    now = datetime.now(UTC)
    try:
        async with db.engine.begin() as conn:
            await conn.run_sync(
                Base.metadata.create_all,
                tables=[Base.metadata.tables[t.__tablename__] for t in tables],
            )
        async with db.session() as session:
            for status in ("published", "draft", "withdrawn"):
                session.add(
                    Content(
                        kind="article",
                        title="测试100%",
                        path="/" + status,
                        author="author",
                        publication_status=status,
                        updated_at=now,
                        published_at=now,
                    )
                )
            for access in ("public", "captcha"):
                session.add(
                    ManagedPage(
                        id=uuid4(),
                        source="registered",
                        type_id="example.page",
                        data={"title": "草稿"},
                        published={"title": "公开版本", "path": "/" + access, "access": access},
                    )
                )
            await session.commit()
            articles = await search(session, Search(kind="article", query="100%"))
            assert [item.path for item in articles.items] == ["/published"]
            pages = await search(session, Search(kind="page"))
            assert [(item.title, item.path) for item in pages.items] == [("公开版本", "/public")]
    finally:
        await db.close()
