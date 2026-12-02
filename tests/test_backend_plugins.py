"""Real extension boundaries: discovery, atomic registration, publication and cleanup."""

import asyncio
import json
import sys
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import pytest
from sqlalchemy import select

from app.core.config import Settings
from app.core.database import Base, Database
from app.core.i18n import i18n
from app.core.plugins.definition import PluginRuntime
from app.core.plugins.loader import plugin_catalog
from app.core.plugins.packages import read_packages
from app.core.plugins.registry import PluginRegistry
from app.core.plugins.state import CATALOG_KEY, enabled_ids, provider_state
from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings
from app.modules.settings.backend_plugins import (
    _prepare_activation,
    install_backend_plugins,
    project_registrations,
    validate_names,
)
from app.modules.settings.defaults import public_settings, stored_settings
from app.modules.settings.extensions_schemas import ExtensionInventory
from app.modules.settings.models import (
    CacheEventRecord,
    FrontendExtensionInventory,
    FrontendNodeRegistry,
    SettingsAudit,
    SettingsDeliveryEvent,
    TranslationOverride,
)
from app.modules.shortcodes.schemas import ShortcodeSource
from tests.plugin_fixtures import FixtureEntry, collect_plugins, define_plugin


def test_single_entry_discovers_arbitrary_internal_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "fixture_plugins"
    directory = root / "free_layout"
    directory.mkdir(parents=True)
    (directory / "my_helpers.py").write_text('TEXT = "Source from a freely named module"')
    (directory / "plugin.py").write_text("""
from app.plugin_sdk import define_plugin, ShortcodeSource
from .my_helpers import TEXT
def setup(registry):
    registry.shortcodes.register(ShortcodeSource(
        name="fixture:card", title="Card", html="<div>{{content}}</div>", example_body=TEXT))
plugin = define_plugin(setup=setup)
""")
    (directory / "plugin-index.json").write_text(
        json.dumps(
            {"format": 3, "info": {"id": "fixture.card", "version": "1.0.0", "title": "Card"}}
        )
    )
    # Helper directories without an entry are not executable plugins.
    (root / "ignored").mkdir()
    (root / "ignored" / "captcha.py").write_text('raise RuntimeError("must not import")')
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        result = read_packages(root, "fixture_plugins")
        assert len(result.plugins) == 1
        assert (
            result.plugins[0].resolve().shortcodes[0].source.example_body.startswith("Source from")
        )
        assert not list(root.rglob("manifest.*"))
    finally:
        for key in list(sys.modules):
            if key == "fixture_plugins" or key.startswith("fixture_plugins."):
                del sys.modules[key]


def test_class_and_function_registration_keeps_legacy_identifiers_and_seals_setup() -> None:
    loaded = plugin_catalog()
    resolved = [p.resolve() for p in loaded.plugins]
    codes = {c.source.name: c for p in resolved for c in p.shortcodes}
    for name in ("notice", "accordion"):
        assert codes[name].id == str(uuid5(NAMESPACE_URL, "everunfold:shortcode:" + name))
    assert codes["example:badge"].source.kind == "leaf"
    assert codes["example:card"].source.kind == "container"
    assert all(not code.editable for code in codes.values())
    retained: list[PluginRegistry] = []
    collect_plugins(
        [(define_plugin(id="test.empty", title="Empty", setup=retained.append), "0" * 64)]
    )
    with pytest.raises(RuntimeError, match="finished"):
        retained[0].locales.register("en", {"late": "no"})
    snapshot = loaded.snapshot()
    snapshot[0]["info"]["title"] = "mutated"
    assert loaded.snapshot()[0]["info"]["title"] != "mutated"
    i18n.replace_plugin_locales(resolved)
    try:
        assert i18n.t("example.cards.card", locale="en") == "Example card"
    finally:
        i18n.replace_plugin_locales([])


def test_duplicate_dependencies_and_invalid_setup_fail_atomically() -> None:
    def setup(registry: PluginRegistry) -> None:
        registry.shortcodes.register(ShortcodeSource(name="same", title="Same", html="{{content}}"))

    a = define_plugin(id="test.a", title="A", setup=setup)
    b = define_plugin(id="test.b", title="B", setup=setup)
    with pytest.raises(ValueError, match="Duplicate backend plugin"):
        collect_plugins([(a, "0" * 64), (a, "0" * 64)])
    with pytest.raises(ValueError, match="Duplicate backend shortcode"):
        collect_plugins([(a, "0" * 64), (b, "0" * 64)])
    a.requires, b.requires = ("test.b",), ("test.a",)
    with pytest.raises(ValueError, match="cyclic"):
        collect_plugins([(a, "0" * 64), (b, "0" * 64)])
    with pytest.raises(ValueError, match="Missing"):
        collect_plugins([(a, "0" * 64)])
    a.requires = ()
    b.setup = lambda registry: None  # type: ignore[method-assign]
    result = collect_plugins([(b, "0" * 64), (a, "0" * 64)])
    assert [p.info.id for p in result.plugins] == ["test.a", "test.b"]

    async def asynchronous(registry: PluginRegistry) -> None:
        pass

    a.setup = asynchronous  # type: ignore[method-assign,assignment]
    with pytest.raises(ValueError, match="synchronous"):
        collect_plugins([(a, "0" * 64)])


def test_lifecycle_cleans_up_partial_startup_in_reverse_dependency_order() -> None:
    calls: list[str] = []

    class Resource(FixtureEntry):
        title = "Resource"

        async def startup(self, context: PluginRuntime) -> None:
            calls.append("start:" + self.id)
            if self.id == "test.b":
                raise RuntimeError("startup failed")

        async def shutdown(self, context: PluginRuntime) -> None:
            calls.append("stop:" + self.id)

    a, b = Resource(), Resource()
    a.id, b.id, b.requires = "test.a", "test.b", ("test.a",)
    catalog = collect_plugins([(b, "0" * 64), (a, "0" * 64)])

    async def run() -> None:
        async with catalog.lifespan(PluginRuntime(role="api", runtime=None)):
            pytest.fail("partially started plugins must not serve requests")

    with pytest.raises(RuntimeError, match="startup failed"):
        asyncio.run(run())
    assert calls == ["start:test.a", "start:test.b", "stop:test.b", "stop:test.a"]


def test_persisted_catalog_controls_projection_and_provider_activation() -> None:
    data: dict[str, Any] = {}
    project_registrations(data, plugin_catalog(), install=True)
    value = public_settings(data)
    assert {item.name for item in value.shortcodes} == {
        "notice",
        "accordion",
        "example:card",
        "example:badge",
        "reply-only",
        "password-area",
    }
    assert CATALOG_KEY not in value.model_dump_json()
    assert public_settings(stored_settings(data, value)) == value
    assert stored_settings(data, value)["shortcodes"] == []
    data["extensions"] = {"disabled_plugins": ["example.cards", "core.captcha-google"]}
    assert {item.name for item in public_settings(data).shortcodes} == {
        "notice",
        "accordion",
        "reply-only",
        "password-area",
    }
    assert not provider_state(data, "google.recaptcha-v2")[0]
    assert provider_state(data, "cloudflare.turnstile")[0]
    assert not provider_state({}, "cloudflare.turnstile")[0]
    assert provider_state({}, "local")[0]
    assert "core.ai-writing" in {item["info"]["id"] for item in data[CATALOG_KEY]}


def test_clean_install_keeps_deployed_plugins_disabled_until_explicitly_enabled() -> None:
    data: dict[str, Any] = {
        CATALOG_KEY: plugin_catalog().snapshot(),
        "extensions": {"enabled_plugins": []},
    }
    preferences = public_settings(data).extensions
    assert preferences.enabled_plugins == []
    assert not preferences.enables("example.cards")
    assert not provider_state(data, "google.recaptcha-v2")[0]
    assert "example:card" not in {item.name for item in public_settings(data).shortcodes}

    data["extensions"]["enabled_plugins"] = ["core.captcha-google"]
    assert provider_state(data, "google.recaptcha-v2")[0]
    assert not provider_state(data, "cloudflare.turnstile")[0]


@pytest.mark.parametrize("enabled", [[], ["test.preapproved"]])
def test_registration_does_not_override_explicit_preferences(enabled: list[str]) -> None:
    extensions = {"enabled_plugins": enabled}
    data: dict[str, Any] = {"extensions": extensions}
    preferences = _prepare_activation(data, set(), {"test.fresh", "test.preapproved"})
    assert data == {"extensions": extensions}
    assert not preferences.enables("test.fresh")
    assert preferences.enables("test.preapproved") == bool(enabled)


def test_legacy_registration_defaults_to_disabled_without_changing_old_choices() -> None:
    data: dict[str, Any] = {"extensions": {"disabled_plugins": ["test.off", "ui.off"]}}
    previous = {"test.on", "test.off"}
    current = previous | {"test.fresh"}
    value = _prepare_activation(data, previous, current)
    assert value.enables("test.on") and value.enables("ui.legacy")
    assert value.disabled_plugins == ["test.fresh", "test.off", "ui.off"]

    remaining = current - previous
    _prepare_activation(data, current, remaining)
    restored = _prepare_activation(data, remaining, current)
    assert restored.enables("test.on")
    assert restored.disabled_plugins == ["test.fresh", "test.off", "ui.off"]

    default = _prepare_activation({}, set(), {"test.fresh"})
    assert default.disabled_plugins == ["test.fresh"]


def test_registration_publishes_defaults_atomically_and_is_idempotent(
    disposable_postgres: str, test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Settings.model_validate(
        {
            **test_settings.model_dump(),
            "database": {"url": disposable_postgres},
            "frontends": {
                "web": {
                    "enabled": True,
                    "settings_receiver_url": "https://receiver.example.test",
                    "nextjs_to_fastapi_token_env": "TEST_FROM_WEB",
                    "fastapi_to_nextjs_token_env": "TEST_TO_WEB",
                }
            },
        }
    )

    def fixture_plugin(identity: str, *requires: str) -> tuple[FixtureEntry, str]:
        def setup(registry: PluginRegistry) -> None:
            registry.shortcodes.register(
                ShortcodeSource(name=identity.replace(".", ":"), title=identity, html="{{content}}")
            )

        return define_plugin(id=identity, title=identity, setup=setup, requires=requires), "0" * 64

    active, inactive = (fixture_plugin(f"test.{name}") for name in ("active", "inactive"))
    new = fixture_plugin("test.new", "test.inactive")
    old_catalog = collect_plugins([active, inactive])
    candidate = collect_plugins([active, inactive, new])

    async def run() -> None:
        database = Database(disposable_postgres)
        try:
            async with database.engine.begin() as connection:
                await connection.run_sync(
                    Base.metadata.create_all,
                    tables=[
                        Base.metadata.tables[model.__tablename__]
                        for model in (
                            SiteSettings,
                            CacheEventRecord,
                            FrontendExtensionInventory,
                            FrontendNodeRegistry,
                            SettingsAudit,
                            SettingsDeliveryEvent,
                            TranslationOverride,
                        )
                    ],
                )
            async with database.session() as session, session.begin():
                session.add(
                    SiteSettings(
                        id=1,
                        data={
                            CATALOG_KEY: old_catalog.snapshot(),
                            "extensions": {"disabled_plugins": ["test.inactive"]},
                        },
                    )
                )
            async with database.session() as session:
                monkeypatch.setattr(
                    "app.modules.settings.backend_plugins.plugin_catalog", lambda: candidate
                )
                assert await install_backend_plugins(session, config)
                assert not await install_backend_plugins(session, config)
                site = await session.get(SiteSettings, 1)
                assert site is not None and site.generation == 2
                assert enabled_ids(site.data) == {"test.active"}
                delivery = (await session.scalars(select(SettingsDeliveryEvent))).one()
                assert delivery.revision == 2
                assert delivery.payload["value"]["extensions"]["disabled_plugins"] == [
                    "test.inactive",
                    "test.new",
                ]
                assert "test:new" not in {
                    item["name"] for item in delivery.payload["value"]["shortcodes"]
                }
                assert (await session.scalars(select(SettingsAudit))).one().revision == 2

            invalid = collect_plugins([fixture_plugin("test.active", "test.new"), inactive, new])
            monkeypatch.setattr(
                "app.modules.settings.backend_plugins.plugin_catalog", lambda: invalid
            )
            async with database.session() as session:
                with pytest.raises(AuthFailure) as failed:
                    await install_backend_plugins(session, config)
                assert failed.value.code == 42298
                await session.rollback()
                site = await session.get(SiteSettings, 1)
                assert site is not None and site.generation == 2
                assert [row["info"]["id"] for row in site.data[CATALOG_KEY]] == [
                    plugin.info.id for plugin in candidate.plugins
                ]
                for row in site.data[CATALOG_KEY]:
                    assert bool(row["shortcodes"]) == (row["info"]["id"] == "test.active")
        finally:
            await database.close()

    asyncio.run(run())


def test_frontend_inventory_cannot_override_backend_or_custom_shortcodes() -> None:
    data: dict[str, Any] = {}
    project_registrations(data, plugin_catalog(), install=True)
    for name in ("notice", "example:card", "custom:spoof"):
        manifest = ExtensionInventory.model_validate(
            {
                "plugins": [
                    {"id": "test.front", "title": "Test", "build": "0" * 64, "shortcodes": [name]}
                ],
                "pages": {"pages": []},
            }
        )
        with pytest.raises(AuthFailure):
            validate_names(data, manifest)
