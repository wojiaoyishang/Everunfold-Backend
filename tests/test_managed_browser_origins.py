"""Browser policy for deployment-bound frontend registrations."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.modules.auth.middleware import AuthBoundaryMiddleware, BusinessCORSMiddleware
from app.modules.settings.browser_origins import ManagedBrowserOrigins
from app.modules.settings.models import FrontendNodeRegistry


def test_only_enabled_and_bound_nodes_share_the_browser_allowlist() -> None:
    nodes = {
        "one": {"base_url": "https://ONE.example.test:443", "enabled": True},
        "two": {"base_url": "https://two.example.test", "enabled": True},
        "disabled": {"base_url": "https://disabled.example.test", "enabled": False},
        "unbound": {"base_url": "https://unbound.example.test", "enabled": True},
    }
    binding = {
        "base_url": "https://internal.example.test",
        "nextjs_to_fastapi_token_env": "INBOUND",
        "fastapi_to_nextjs_token_env": "OUTBOUND",
    }
    record = FrontendNodeRegistry(
        id=1, revision=1, nodes=nodes, bindings=dict.fromkeys(("one", "two", "disabled"), binding)
    )

    additional = ["https://extra.example.test"]

    class Session:
        async def scalar(self, query):
            from app.modules.content.models import SiteSettings

            return additional if query.column_descriptions[0]["entity"] is SiteSettings else record

    @asynccontextmanager
    async def session_factory() -> AsyncIterator[Session]:
        yield Session()

    app = FastAPI()
    cors = SimpleNamespace(
        allowed_origins=["https://legacy.example.test"], use_frontend_registry=True
    )
    app.state.runtime = SimpleNamespace(
        settings=SimpleNamespace(cors=cors),
        database=SimpleNamespace(session_factory=session_factory),
    )
    app.add_middleware(AuthBoundaryMiddleware, allowed_origins=cors.allowed_origins)
    app.add_middleware(BusinessCORSMiddleware, allowed_origins=cors.allowed_origins)
    app.add_middleware(ManagedBrowserOrigins)

    @app.post("/v1/admin/example")
    def write() -> dict[str, bool]:
        return {"ok": True}

    with TestClient(app) as client:
        for name in ("one", "two", "legacy", "extra", "disabled", "unbound", "internal", "other"):
            origin = f"https://{name}.example.test"
            allowed = name in {"one", "two", "legacy", "extra"}
            options = client.options(
                "/v1/admin/example",
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "X-CSRF-Token",
                },
            )
            response = client.post("/v1/admin/example", headers={"Origin": origin})
            assert options.status_code == (200 if allowed else 400)
            assert response.status_code == (200 if allowed else 403)
            assert response.headers.get("access-control-allow-origin") == (
                origin if allowed else None
            )
        additional.clear()
        assert (
            client.post(
                "/v1/admin/example", headers={"Origin": "https://extra.example.test"}
            ).status_code
            == 403
        )
        record.nodes = {**nodes, "two": {"base_url": "https://new.example.test", "enabled": True}}
        assert (
            client.post(
                "/v1/admin/example", headers={"Origin": "https://two.example.test"}
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/v1/admin/example", headers={"Origin": "https://new.example.test"}
            ).status_code
            == 200
        )


def test_custom_origins_reject_non_origins_and_normalize_defaults() -> None:
    import pytest
    from pydantic import ValidationError

    from app.modules.settings.cors_settings import SaveBrowserOrigins

    change = SaveBrowserOrigins(
        expected_revision=0,
        allowed_origins=[
            "https://ONE.test:443/",
            "https://one.test",
            "http://[::1]:3000",
        ],
    )
    assert change.allowed_origins == ["http://[::1]:3000", "https://one.test"]
    for invalid in [
        "*",
        "null",
        "https://*.test",
        "file:///tmp/x",
        "http://x.test/a",
        "https://me@x.test",
        "https://x.test/?x",
        "https://x.test/#",
        "https://x.test:99999",
    ]:
        with pytest.raises(ValidationError):
            SaveBrowserOrigins(expected_revision=0, allowed_origins=[invalid])


def test_site_origin_changes_apply_across_sessions(disposable_postgres: str, test_settings) -> None:
    import asyncio
    from uuid import uuid4

    import pytest
    from sqlalchemy import select

    from app.core.database import Database
    from app.modules.auth.permissions import Actor
    from app.modules.auth.service import AuthFailure
    from app.modules.content.models import SiteSettings
    from app.modules.settings.browser_origins import is_managed_origin
    from app.modules.settings.cors_settings import SaveBrowserOrigins
    from app.modules.settings.defaults import public_settings
    from app.modules.settings.models import SettingsAudit
    from app.modules.settings.router import Access, update_browser_origins
    from app.modules.settings.service import SettingsService

    async def exercise() -> None:
        database = Database(disposable_postgres)
        try:
            async with database.engine.begin() as connection:
                await connection.run_sync(SiteSettings.__table__.create)
                await connection.run_sync(SettingsAudit.__table__.create)
            async with database.session() as session:
                session.add(SiteSettings(id=1, data={}))
                await session.commit()
            runtime = SimpleNamespace(settings=test_settings, database=database)
            origin = "https://child.test"
            admin = Actor(uuid4(), "admin", "Admin", "admin", {})
            change = SaveBrowserOrigins(expected_revision=0, allowed_origins=[origin])
            assert not await is_managed_origin(runtime, origin)
            async with database.session() as session:
                service = SettingsService(session, test_settings)
                with pytest.raises(AuthFailure) as denied:
                    await update_browser_origins(
                        change, Access(service, Actor(uuid4(), "e", "E", "editor", {}))
                    )
                assert denied.value.status == 403
                await update_browser_origins(change, Access(service, admin))
                record = await service.site()
                assert (
                    record.generation == 1
                    and origin not in public_settings(record.data).model_dump_json()
                )
            assert await is_managed_origin(runtime, origin)
            assert not await is_managed_origin(runtime, origin + ".other.test")
            async with database.session() as session:
                ctx = Access(SettingsService(session, test_settings), admin)
                with pytest.raises(AuthFailure) as conflict:
                    await update_browser_origins(change, ctx)
                assert conflict.value.status == 409
                await update_browser_origins(
                    SaveBrowserOrigins(expected_revision=1, allowed_origins=[]), ctx
                )
                rows = list(
                    (
                        await session.scalars(
                            select(SettingsAudit).order_by(SettingsAudit.revision)
                        )
                    ).all()
                )
                assert [row.revision for row in rows] == [1, 2]
            assert not await is_managed_origin(runtime, origin)
        finally:
            await database.close()

    asyncio.run(exercise())
