"""Boundary checks for the administrator's public settings and node policy."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.modules.content.schemas import SiteDTO
from app.modules.settings.defaults import public_settings, stored_settings
from app.modules.settings.extensions_schemas import InstalledTheme
from app.modules.settings.publishing_preferences import ReadingTypography
from app.modules.settings.schemas import (
    CachePolicy,
    CodePreferences,
    FooterLink,
    FooterPreferences,
    MenuItem,
    SettingsDelivery,
    SitePreferences,
    ThemePreferences,
)
from tools.export_settings_contract import build_schema


def test_settings_contract_matches_published_artifact() -> None:
    assert (
        json.loads(Path("contracts/settings-v1.schema.json").read_text(encoding="utf-8"))
        == build_schema()
    )


def test_theme_recommendations_are_optional_and_canonical() -> None:
    assert InstalledTheme(id="argon", title="Argon").recommended_plugins is None
    assert (
        InstalledTheme(id="argon", title="Argon", recommended_plugins=[]).recommended_plugins == []
    )
    assert InstalledTheme(
        id="argon", title="Argon", recommended_plugins=["core.gallery", "core.book"]
    ).recommended_plugins == ["core.book", "core.gallery"]


@pytest.mark.parametrize(
    "plugins",
    [["book"], ["core.book", "core.book"], [f"core.plugin-{index}" for index in range(101)]],
)
def test_theme_recommendations_reject_invalid_lists(plugins: list[str]) -> None:
    with pytest.raises(ValidationError):
        InstalledTheme(id="argon", title="Argon", recommended_plugins=plugins)


def test_public_snapshot_site_contract_matches_public_dto() -> None:
    artifact = json.loads(Path("contracts/public-v0.1.schema.json").read_text(encoding="utf-8"))
    site = SiteDTO.model_json_schema(ref_template="#/definitions/{model}")
    definitions = site.pop("$defs", {})
    assert artifact["definitions"]["Site"] == site
    for name, value in definitions.items():
        assert artifact["definitions"][name] == value


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "//evil.test/x",
        "https://user:secret@example.com",
        "/\\evil",
        "https://example.com/\n",
    ],
)
def test_settings_reject_unsafe_urls(url: str) -> None:
    with pytest.raises(ValidationError):
        MenuItem(id="nav", label="link", href=url)


def test_blank_navigation_is_authoritative_and_legacy_settings_survive() -> None:
    original = {
        "name": "Campfire",
        "author": "Author",
        "description": "Original",
        "notice": "",
        "navigation": [],
    }
    value = public_settings(original)
    value.site.description = "Changed"
    value.site.navigation = []
    stored = stored_settings(original, value)
    assert public_settings(stored) == value
    assert stored["navigation"] == []
    assert stored["description"] == "Changed"


def test_navigation_labels_are_independent_by_language_and_legacy_values_survive() -> None:
    menu = MenuItem(
        id="home",
        label="首页",
        labels={"zh-CN": "首页", "en": "Home"},
        href="/",
    )
    assert menu.labels == {"zh-CN": "首页", "en": "Home"}
    original = {
        "name": "Campfire",
        "author": "A",
        "description": "",
        "navigation": [menu.model_dump(mode="json")],
    }
    value = public_settings(original)
    assert value.site.navigation[0].labels["en"] == "Home"
    assert public_settings(stored_settings(original, value)) == value
    for invalid in (
        {"bad code": "Home"},
        {"en": "   "},
        {"en": "\n"},
        {"en": "x" * 61},
    ):
        with pytest.raises(ValidationError):
            MenuItem(id="home", label="首页", labels=invalid, href="/")


def test_navigation_is_owned_by_each_theme_and_legacy_site_navigation_remains_valid() -> None:
    site_menu = MenuItem(id="site-home", label="首页", href="/")
    theme_menu = MenuItem(id="theme-home", label="Home", href="/")
    original = {
        "name": "Campfire",
        "author": "A",
        "description": "",
        "navigation": [site_menu.model_dump(mode="json")],
        "theme_options": {
            "argon": ThemePreferences(navigation=[theme_menu]).model_dump(mode="json"),
            "paper": ThemePreferences(paper_tone="white").model_dump(mode="json"),
        },
        "extensions": {"theme": "argon"},
    }
    value = public_settings(original)
    assert value.site.navigation[0].id == "site-home"
    assert value.theme.navigation is not None
    assert value.theme.navigation[0].id == "theme-home"
    assert value.theme_options["paper"].navigation is None
    stored = stored_settings(original, value)
    assert stored["navigation"][0]["id"] == "site-home"
    assert stored["theme_options"]["argon"]["navigation"][0]["id"] == "theme-home"


def test_reading_typography_defaults_and_site_settings_round_trip() -> None:
    original = {"name": "Campfire", "author": "A", "description": ""}
    settings = public_settings(original)
    reading = settings.site.reading
    assert reading.typography == ReadingTypography(
        desktop_font_size=16.5,
        mobile_font_size=15,
        desktop_line_height=1.95,
        mobile_line_height=1.75,
    )
    assert "typography" not in reading.model_dump()
    reading.typography = ReadingTypography(mobile_font_size=14.5, desktop_line_height=2.25)
    assert public_settings(stored_settings(original, settings)).site.reading == reading
    for field, value in (
        ("desktop_font_size", 13.5),
        ("mobile_font_size", 22.5),
        ("mobile_line_height", 1.1),
        ("desktop_line_height", 2.55),
    ):
        with pytest.raises(ValidationError):
            ReadingTypography.model_validate({field: value})


def test_theme_display_survives_reads_switches_and_legacy_defaults() -> None:
    original = {
        "author_tagline": "Original motto",
        "notice_title": "Site notice",
        "notice": "Original notice",
        "footer": {"html": "<p>Legacy footer</p>"},
        "reading": {
            "time_zone": "UTC",
            "date_format": "dmy",
            "typography": {"mobile_font_size": 17},
        },
        "theme_options": {"paper": {"notice": "", "typography": {"desktop_font_size": 20}}},
    }
    value = public_settings(original)
    assert value.theme.notice is None
    assert value.site.reading.typography.mobile_font_size == 17
    assert value.site.footer.html == "<p>Legacy footer</p>"
    paper = value.theme_options["paper"]
    assert paper.notice == ""
    assert paper.typography and paper.typography.desktop_font_size == 20
    value.theme.notice = "Argon notice"
    stored = stored_settings(original, value)
    stored["extensions"]["theme"] = "paper"
    switched = public_settings(stored)
    assert switched.theme.notice == ""
    assert switched.theme_options["argon"].notice == "Argon notice"
    assert switched.site.reading.date_format == "dmy"
    policy = CachePolicy.model_validate(
        {
            "site_overrides": {"notice": "Legacy node"},
            "theme_overrides": {"paper": {}, "argon": {"notice": ""}},
        }
    )
    assert CachePolicy.model_validate(policy.model_dump()) == policy
    assert policy.theme_overrides["argon"].notice == ""
    assert policy.theme_overrides["paper"].notice is None
    assert "theme_overrides" not in CachePolicy().model_dump()
    with pytest.raises(ValidationError):
        CachePolicy.model_validate({"theme_overrides": {"../bad": {}}})


def test_code_preferences_are_bounded_and_legacy_defaults_round_trip() -> None:
    original = {"name": "Campfire", "author": "A", "description": ""}
    value = public_settings(original)
    assert value.theme.code == CodePreferences()
    value.theme.code = CodePreferences(
        light_scheme="github", line_numbers=False, collapse_lines=24, font_size=14
    )
    assert public_settings(stored_settings(original, value)) == value
    for invalid in [
        {"light_scheme": "custom.css"},
        {"collapse_lines": -1},
        {"collapse_lines": 201},
        {"font_size": "14"},
        {"tab_size": 9},
        {"line_height": 0.2},
        {"font_media_id": "https://untrusted.test/font.woff2"},
        {"extra": True},
    ]:
        with pytest.raises(ValidationError):
            CodePreferences.model_validate(invalid)


def test_theme_options_are_isolated_per_theme_and_legacy_values_migrate() -> None:
    original = {
        "name": "Campfire",
        "author": "Author",
        "description": "",
        "hero_title": "Legacy hero",
        "theme": {"accent": "#123456"},
        "extensions": {"theme": "paper"},
    }
    value = public_settings(original)
    assert value.theme.accent == "#123456"
    assert value.theme_options["paper"].accent == "#123456"
    value.theme_options["paper"].paper_tone = "gray"
    value.theme_options["argon"] = value.theme_options["paper"].model_copy(
        update={"accent": "#abcdef", "paper_tone": "white"}
    )
    stored = stored_settings(original, value)
    restored = public_settings(stored)
    assert restored.theme.accent == "#123456"
    assert restored.theme.paper_tone == "gray"
    assert restored.theme_options["argon"].accent == "#abcdef"


def test_footer_links_and_glossary_settings_validate() -> None:
    footer = FooterPreferences(
        copyright="Copyright",
        links=[FooterLink(id="beian", label="备案", href="https://example.com")],
        html="<p>Footer</p>",
    )
    assert footer.links[0].href == "https://example.com"
    assert footer.model_dump()["html"] == "<p>Footer</p>"
    assert "html" not in FooterPreferences().model_dump()
    with pytest.raises(ValidationError):
        FooterPreferences(html="a" * 8001)
    with pytest.raises(ValidationError):
        FooterPreferences(
            links=[
                FooterLink(id="same", label="A", href="/a"),
                FooterLink(id="same", label="B", href="/b"),
            ]
        )


def test_site_font_scale_default_and_saved_value() -> None:
    assert ThemePreferences().font_scale_percent == 100
    assert "font_scale_percent" not in ThemePreferences().model_dump()
    preferences = ThemePreferences(font_scale_percent=125)
    assert preferences.model_dump()["font_scale_percent"] == 125
    for value in (74, 151, 90.5, "120"):
        with pytest.raises(ValidationError):
            ThemePreferences.model_validate({"font_scale_percent": value})


def test_theme_header_heights_survive_saving_and_node_delivery() -> None:
    original = {"theme_options": {"argon": {}, "paper": {"header_height_mobile": 68}}}
    settings = public_settings(original)
    assert (settings.theme.header_height_desktop, settings.theme.header_height_mobile) == (71, 56)
    assert "header_height_desktop" not in settings.theme.model_dump()
    assert "header_height_mobile" not in settings.theme.model_dump()
    settings.theme.header_height_desktop = 120
    settings.theme.header_height_mobile = 48
    stored = stored_settings(original, settings)
    delivery = SettingsDelivery(
        node_id="web-main",
        source_epoch="00000000-0000-4000-8000-000000000001",
        revision=2,
        resource="public-settings",
        value=public_settings(stored),
    ).model_dump(mode="json")["value"]
    assert delivery["theme"]["header_height_desktop"] == 120
    assert delivery["theme"]["header_height_mobile"] == 48
    assert delivery["theme_options"]["paper"]["header_height_mobile"] == 68
    assert "header_height_desktop" not in delivery["theme_options"]["paper"]
    stored["extensions"]["theme"] = "paper"
    switched = public_settings(stored)
    assert (switched.theme.header_height_desktop, switched.theme.header_height_mobile) == (71, 68)
    for field in ("header_height_desktop", "header_height_mobile"):
        for invalid in (47, 121, 72.5, "72", True):
            with pytest.raises(ValidationError):
                ThemePreferences.model_validate({field: invalid})


def test_duplicate_navigation_ids_and_missing_title_placeholder_rejected() -> None:
    with pytest.raises(ValidationError):
        SitePreferences(
            name="Site",
            author="A",
            description="",
            navigation=[
                MenuItem(id="same", label="A", href="/"),
                MenuItem(id="same", label="B", href="/b"),
            ],
        )
    with pytest.raises(ValidationError):
        SitePreferences(name="Site", author="A", description="", title_template="%site%")


def test_policy_is_bounded_and_cannot_expire_public_snapshots() -> None:
    for invalid in [
        {"snapshot_ttl": 60},
        {"request_timeout_seconds": 31},
        {"dynamic_freshness_seconds": 0},
        {"request_timeout_seconds": "8"},
    ]:
        with pytest.raises(ValidationError):
            CachePolicy.model_validate(invalid)


def test_scheduler_import_does_not_load_business_or_api() -> None:
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import app.entrypoints.scheduler; "
            "assert 'app.modules.settings.delivery' not in sys.modules; "
            "assert 'app.entrypoints.api' not in sys.modules",
        ],
        cwd=root,
        env={**os.environ, "CONFIG_FILE": str(root / "config.example.toml")},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_notice_title_is_optional_and_round_trips_without_losing_legacy_content() -> None:
    original = {
        "name": "Campfire",
        "author": "Author",
        "description": "",
        "notice": "Existing notice",
    }
    value = public_settings(original)
    assert value.site.notice_title == "" and value.site.notice == "Existing notice"
    value.site.notice_title = "Announcement"
    stored = stored_settings(original, value)
    assert public_settings(stored).site.notice_title == "Announcement"
    assert stored["notice"] == "Existing notice"
    with pytest.raises(ValidationError):
        SitePreferences(name="Site", author="A", description="", notice_title="x" * 121)


def test_sidebar_profile_preserves_empty_links_and_validates_destinations() -> None:
    value = public_settings({"name": "Campfire", "author": "Yishang"})
    assert value.theme.sidebar_profile.personal_links is None
    value.theme.sidebar_profile.personal_links = []
    value.theme.hero_animation = "typewriter"
    stored = public_settings(stored_settings({}, value))
    assert stored.theme.sidebar_profile.personal_links == []
    assert stored.theme.hero_animation == "typewriter"

    for profile in (
        {"articles_url": "//example.test/path"},
        {"friend_links": [{"id": "friend", "label": "Friend", "href": "javascript:alert(1)"}]},
        {"personal_links": [{"id": "link", "label": " ", "href": "/about"}]},
    ):
        with pytest.raises(ValidationError):
            ThemePreferences.model_validate({"sidebar_profile": profile})


def test_sidebar_navigation_keeps_empty_values_separate_from_inherited_values() -> None:
    state = public_settings({"name": "Campfire", "author": "Yishang"})
    assert state.theme.sidebar_navigation.menu is None
    state.theme.sidebar_navigation.menu = []
    state.theme.sidebar_navigation.alias = ""
    restored = public_settings(stored_settings({}, state))
    assert restored.theme.sidebar_navigation.menu == []
    assert restored.theme.sidebar_navigation.alias == ""
    assert restored.theme.sidebar_navigation.title is None
    with pytest.raises(ValidationError, match="duplicate menu identifiers"):
        ThemePreferences.model_validate(
            {
                "sidebar_navigation": {
                    "menu": [
                        {"id": "duplicate", "href": "/", "label": "Home"},
                        {"id": "duplicate", "href": "/about", "label": "About"},
                    ]
                }
            }
        )


def test_header_brand_preserves_legacy_logo_and_stores_mode_per_theme() -> None:
    state = public_settings(
        {
            "name": "Campfire",
            "hero_title": "Banner title",
            "theme": {"header_logo_url": "/mark.png"},
            "theme_options": {"paper": {"header_brand_text": "Paper"}},
        }
    )
    assert state.theme.header_brand_mode == "both"
    assert state.theme.header_brand_text == ""
    assert state.theme.header_logo_url == "/mark.png"
    state.theme.header_brand_mode = "text"
    state.theme.header_brand_text = "Top bar"
    restored = public_settings(stored_settings({}, state))
    assert restored.theme.header_brand_mode == "text"
    assert restored.theme.header_brand_text == "Top bar"
    assert restored.theme.header_logo_url == "/mark.png"
    assert restored.theme.hero_title == "Banner title"
    assert restored.theme_options["paper"].header_brand_text == "Paper"

    for invalid in ({"header_brand_mode": "hidden"}, {"header_brand_text": "x" * 161}):
        with pytest.raises(ValidationError):
            ThemePreferences.model_validate(invalid)


def test_wheel_scroll_preferences_round_trip_and_reject_invalid_values() -> None:
    legacy = public_settings({})
    assert legacy.theme.wheel_scroll.inertia_ms == 70
    assert "wheel_scroll" not in legacy.theme.model_dump()
    changed = public_settings(
        {"theme_options": {"argon": {"wheel_scroll": {"enabled": False, "inertia_ms": 95}}}}
    )
    restored = public_settings(stored_settings({}, changed))
    assert restored.theme.wheel_scroll.model_dump() == {
        "enabled": False,
        "inertia_ms": 95,
        "distance_percent": 100,
        "acceleration_percent": 80,
    }
    for invalid in (
        {"enabled": "off"},
        {"inertia_ms": 0},
        {"distance_percent": 201},
        {"acceleration_percent": -5},
        {"inertia_ms": 73},
    ):
        with pytest.raises(ValidationError):
            ThemePreferences.model_validate({"wheel_scroll": invalid})


@pytest.mark.anyio
async def test_home_excerpt_font_uses_validated_media(
    disposable_postgres: str,
    test_settings: Settings,
) -> None:
    from uuid import uuid4

    from app.core.database import Database
    from app.modules.auth.service import AuthFailure
    from app.modules.media.models import MediaAsset
    from app.modules.settings.models import TranslationOverride
    from app.modules.settings.service import SettingsService

    assert "excerpt_font" not in public_settings({}).theme.feed.model_dump()
    database = Database(disposable_postgres)
    try:
        async with database.engine.begin() as connection:
            await connection.run_sync(MediaAsset.__table__.create)
            await connection.run_sync(TranslationOverride.__table__.create)
        font_id, image_id = uuid4(), uuid4()
        async with database.session() as session:
            for asset_id, mime, ext, info in (
                (
                    font_id,
                    "font/woff2",
                    "woff2",
                    {
                        "family": "Example",
                        "format": "woff2",
                        "style": "normal",
                        "weight_min": 400,
                        "weight_max": 400,
                    },
                ),
                (image_id, "image/png", "png", None),
            ):
                session.add(
                    MediaAsset(
                        id=asset_id,
                        filename=f"example.{ext}",
                        uploader_id=uuid4(),
                        mime=mime,
                        size=1,
                        sha256="0" * 64,
                        object_key=f"2026/12/{asset_id}/original.{ext}",
                        status="ready",
                        font_info=info,
                    )
                )
            await session.commit()
            service = SettingsService(session, test_settings)
            value = public_settings(
                {
                    "theme_options": {
                        "argon": {
                            "feed": {
                                "excerpt_font": {
                                    "font_media_id": f"media:{font_id}",
                                    "font_url": "https://incorrect.test/asset.woff2",
                                }
                            }
                        },
                        "paper": {},
                    }
                }
            )
            resolved = await service.resolve(value)
            excerpt = resolved.theme.feed.excerpt_font
            assert excerpt and excerpt.font_info and excerpt.font_info.family == "Example"
            assert (
                excerpt.font_url
                == test_settings.media_base_url + f"/2026/12/{font_id}/original.woff2"
            )
            assert not resolved.theme.font_media_id
            assert resolved.theme_options["paper"].feed.excerpt_font is None
            assert public_settings(stored_settings({}, resolved)).theme.feed.excerpt_font == excerpt

            selected = value.theme_options["argon"].feed.excerpt_font
            assert selected is not None
            selected.font_media_id = f"media:{image_id}"
            with pytest.raises(AuthFailure, match="资源类型不匹配"):
                await service.resolve(value)
    finally:
        await database.close()
