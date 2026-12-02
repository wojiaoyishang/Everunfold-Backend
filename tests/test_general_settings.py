import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import FrontendConfig, Settings
from app.core.database import Base
from app.core.plugins.general_settings import GeneralSettings, read_backend_general_values
from app.core.plugins.loader import PluginCatalog, plugin_catalog
from app.core.plugins.state import CATALOG_KEY
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings
from app.modules.pages.schemas import PageManifest
from app.modules.settings import general
from app.modules.settings.extensions_schemas import ExtensionInventory
from app.modules.settings.general_schemas import (
    GeneralComponent,
    GeneralEdit,
    GeneralManifest,
    GeneralMenu,
    GeneralMeta,
    GeneralPage,
    GeneralPatch,
    GeneralSave,
    GeneralSection,
    GeneralValues,
)
from app.modules.settings.models import (
    FrontendExtensionInventory,
    FrontendNodeRegistry,
    NodePolicy,
    SettingsAudit,
    SettingsDeliveryEvent,
)
from app.modules.settings.node_plugin_schemas import (
    NodeWorkspace,
    PluginWorkspace,
    WorkspacePackage,
    WorkspacePage,
)
from app.modules.settings.router import Access
from app.modules.settings.service import SettingsService

OWNER = "core.media-mirror-sender"
PAGE = f"backend.{OWNER}.settings"
FIELD = f"{OWNER}.caption"
ADMIN = Actor(uuid4(), "admin", "管理员", "admin", {})


def menu(page: str) -> GeneralMenu:
    return GeneralMenu(
        meta=GeneralMeta(page_id=page), label="设置", icon="media", permission="settings:read"
    )


def field(owner: str, section: str) -> GeneralComponent:
    return GeneralComponent(
        id=f"{owner}.caption",
        section=section,
        kind="field",
        value_type="string",
        control="form.text",
        label="标题",
    )


def register(settings: GeneralSettings) -> None:
    page = settings.register(menu(PAGE))
    section = f"{OWNER}.display"
    page.sections.add(GeneralSection(id=section, label="展示"))
    page.components.add(field(OWNER, section))


def test_template_api_and_node_scope() -> None:
    initial = GeneralPage(
        menu=menu("core.settings.site"), sections=[GeneralSection(id="site.main", label="主要")]
    )
    item = next(p for p in plugin_catalog().plugins if p.info.id == OWNER)

    def broken(settings: GeneralSettings) -> None:
        page = settings.page(initial.menu.meta)
        assert page
        page.components.add(field(OWNER, "site.main"))
        page.components.add(field(OWNER, "site.main"))

    backend = PluginCatalog((replace(item, general_settings=(register, broken)),))
    inventory = ExtensionInventory(
        pages=PageManifest(pages=[]), general_settings=GeneralManifest(pages=[initial])
    )
    frontend = "example.front"
    plugin_page = GeneralPage(
        menu=menu(f"plugins.{frontend}.page.settings"),
        sections=initial.sections,
        components=[field(frontend, "site.main")],
    )
    workspace = NodeWorkspace(
        status="ready",
        node_id="node",
        source_epoch=str(uuid4()),
        revision=1,
        reported_at=None,
        plugins=[
            WorkspacePackage(
                id=frontend,
                build="a" * 64,
                workspace=PluginWorkspace(
                    pages=[WorkspacePage(id="settings", permission="settings:read", label="设置")],
                    general_settings=GeneralManifest(
                        pages=[plugin_page],
                        edits=[
                            GeneralEdit(
                                page_id=initial.menu.meta.page_id,
                                component=field(frontend, "site.main"),
                            ),
                            GeneralEdit(
                                page_id=PAGE, component=field(frontend, f"{OWNER}.display")
                            ),
                        ],
                    ),
                ),
            )
        ],
    )
    result = general.compose(inventory, workspace, ADMIN, backend, {OWNER: item.info.build})
    assert result.backend_page_owners == {PAGE: OWNER}
    assert [p.menu.meta.page_id for p in result.pages] == [
        initial.menu.meta.page_id,
        plugin_page.menu.meta.page_id,
        PAGE,
    ]
    assert [c.id for c in result.pages[0].components] == [f"{frontend}.caption"]
    assert [(s.side, s.fields) for s in result.sources[PAGE]] == [
        ("backend", [FIELD]),
        ("frontend", [f"{frontend}.caption"]),
    ]
    receipt = general.compose(
        inventory, workspace, None, backend, {OWNER: item.info.build}, frontend_edits=False
    )
    assert [c.id for c in receipt.pages[-1].components] == [FIELD]
    assert result.sources[plugin_page.menu.meta.page_id][0].side == "frontend"
    assert not initial.components
    member = replace(ADMIN, role="member")
    assert not general.compose(
        inventory, workspace, member, backend, {OWNER: item.info.build}
    ).pages
    assert not general.compose(
        inventory, workspace.model_copy(update={"status": "pending"}), ADMIN, backend, {}
    ).sources
    assert not general.compose(
        inventory,
        workspace.model_copy(update={"status": "disabled"}),
        ADMIN,
        backend,
        {OWNER: item.info.build},
    ).pages
    handle = GeneralSettings([initial], frontend)
    handle.menus()[0].label = "另一名称"
    assert handle.menus()[0].label == "设置"
    with pytest.raises(ValueError):
        handle.register(menu("core.settings.admin"))
    page = handle.page(initial.menu.meta)
    assert page
    page.components.add(field(frontend, "site.main"))
    page.components.update(f"{frontend}.caption", GeneralPatch(label="新标题"))
    with pytest.raises(ValidationError):
        page.components.update(f"{frontend}.caption", GeneralPatch(control="form.boolean"))


def test_private_values_and_concurrent_writes(
    disposable_postgres: str, test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = next(p for p in plugin_catalog().plugins if p.info.id == OWNER)
    catalog = PluginCatalog((replace(item.resolve(), general_settings=(register,)),))
    monkeypatch.setattr(general, "plugin_catalog", lambda: catalog)
    epoch = uuid4()
    config = test_settings.model_copy(
        update={
            "frontends": {
                "node": FrontendConfig(
                    enabled=True,
                    base_url="https://node.example",
                    nextjs_to_fastapi_token_env="TEST_IN",
                    fastapi_to_nextjs_token_env="TEST_OUT",
                )
            }
        }
    )

    async def exercise() -> None:
        engine = create_async_engine(disposable_postgres)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        tables = [
            SiteSettings,
            FrontendExtensionInventory,
            FrontendNodeRegistry,
            NodePolicy,
            SettingsAudit,
            SettingsDeliveryEvent,
        ]
        try:
            async with engine.begin() as connection:
                await connection.run_sync(
                    Base.metadata.create_all,
                    tables=[Base.metadata.tables[t.__tablename__] for t in tables],
                )
            async with sessions.begin() as session:
                session.add(
                    SiteSettings(
                        id=1,
                        source_epoch=epoch,
                        data={
                            CATALOG_KEY: catalog.snapshot(),
                            "extensions": {"enabled_plugins": [OWNER]},
                            "untouched": 42,
                        },
                    )
                )
                session.add(
                    FrontendExtensionInventory(
                        node_id="node",
                        data=ExtensionInventory(pages=PageManifest(pages=[])).model_dump(
                            mode="json"
                        ),
                        reported_at=datetime.now(UTC),
                    )
                )

            async def save(value: str) -> int:
                async with sessions() as session:
                    ctx = Access(SettingsService(session, config), ADMIN)
                    payload = GeneralSave(
                        changes={FIELD: value},
                        expected_revision=1,
                        expected_build=item.info.build,
                        source_epoch=epoch,
                    )
                    try:
                        response = await general.save_values(
                            "node", PAGE, "backend", OWNER, ctx, payload
                        )
                        return GeneralValues.model_validate(response.data).revision
                    except AuthFailure as error:
                        return error.status

            assert sorted(await asyncio.gather(save("private-alpha"), save("private-beta"))) == [
                2,
                409,
            ]
            async with sessions() as session:
                ctx = Access(SettingsService(session, config), ADMIN)
                response = await general.read_values("node", PAGE, "backend", OWNER, ctx)
                assert response.data.values[FIELD] in ("private-alpha", "private-beta")
                stored = await read_backend_general_values(session, OWNER, PAGE)
                assert stored == response.data
                assert not (await read_backend_general_values(session, "other.plugin", PAGE)).values
                assert "no-store" in response.headers["cache-control"]
                payload = GeneralSave(
                    changes={"example.other": "x"},
                    expected_revision=2,
                    expected_build=item.info.build,
                    source_epoch=epoch,
                )
                for data, status in [
                    (payload, 422),
                    (payload.model_copy(update={"expected_build": "f" * 64}), 409),
                    (payload.model_copy(update={"source_epoch": uuid4()}), 409),
                ]:
                    with pytest.raises(AuthFailure) as failure:
                        await general.save_values("node", PAGE, "backend", OWNER, ctx, data)
                    assert failure.value.status == status
                with pytest.raises(AuthFailure) as failure:
                    await general.read_values(
                        "node",
                        PAGE,
                        "backend",
                        OWNER,
                        replace(ctx, actor=replace(ADMIN, role="member")),
                    )
                assert failure.value.status == 403
                assert await session.scalar(select(func.count()).select_from(SettingsAudit)) == 1
                audit = await session.scalar(select(SettingsAudit))
                assert (
                    audit
                    and audit.changes["keys"] == [FIELD]
                    and "private-" not in str(audit.changes)
                )
                site = await ctx.service.site()
                assert site.data["untouched"] == 42 and site.generation == 1
        finally:
            await engine.dispose()

    asyncio.run(exercise())
