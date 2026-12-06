"""Upgrade legacy public values on read, without overwriting explicit empty preferences."""

from typing import Any

from app.core.plugins.state import public_shortcodes
from app.modules.comments.discussion_schema import DISCUSSION_CONFIG_KEY
from app.modules.pages.availability import SHARED_FRONTEND
from app.modules.settings.cdn_schemas import public_cdn
from app.modules.settings.extensions_schemas import ExtensionPreferences
from app.modules.settings.page_injection_schemas import (
    PLUGIN_ID,
    STORE_KEY,
    PageInjection,
    PageInjectionState,
)
from app.modules.settings.schemas import PublicSettings, SitePreferences, ThemePreferences


def public_page_injections(
    data: dict[str, Any], extensions: ExtensionPreferences
) -> list[PageInjection]:
    if not extensions.enables(PLUGIN_ID) and not data.get("_node_page_injections"):
        return []
    return [
        rule
        for rule in PageInjectionState.model_validate(data.get(STORE_KEY, {})).rules
        if rule.enabled and rule.can_target("public")
    ]


def public_settings(data: dict[str, Any]) -> PublicSettings:
    menu = []
    for index, item in enumerate(data.get("navigation", [])):
        entry = {**item, "id": item.get("id") or f"menu-{index + 1}"}
        if not entry.get("icon"):
            entry["icon"] = "home" if entry.get("href") == "/" else "link"
        menu.append(entry)
    site = {key: data[key] for key in SitePreferences.model_fields if key in data}
    site.update(
        name=data.get("name") or "Everunfold",
        description=data.get("description", ""),
        author=data.get("author") or "Admin",
        avatar_url=data.get("avatar_url") or "",
        navigation=menu,
    )
    legacy_theme = {
        **data.get("theme", {}),
        "hero_title": data.get("hero_title", data.get("name", "Everunfold")),
        "hero_subtitle": data.get("hero_subtitle", ""),
        "background_url": data.get("hero_url") or "",
    }
    extensions = ExtensionPreferences.model_validate(data.get("extensions", {}))
    active_theme = extensions.theme or "argon"
    profiles = {
        key: ThemePreferences.model_validate(value)
        for key, value in data.get("theme_options", {}).items()
    }
    if active_theme not in profiles:
        profiles[active_theme] = ThemePreferences.model_validate(legacy_theme)
    return PublicSettings(
        site=SitePreferences.model_validate(site),
        theme=profiles[active_theme],
        theme_options=profiles,
        shortcodes=[*public_shortcodes(data), *data.get("shortcodes", [])],
        extensions=extensions,
        shared_frontend_plugins=data.get(SHARED_FRONTEND, {}).get("builds"),
        comments_disabled=(data.get(DISCUSSION_CONFIG_KEY) or {}).get("comments_disabled") is True,
        page_injections=public_page_injections(data, extensions),
        cdn=public_cdn(data, extensions),
    )


def stored_settings(original: dict[str, Any], value: PublicSettings) -> dict[str, Any]:
    active_theme = value.extensions.theme or "argon"
    profiles = {
        key: profile.model_dump(mode="json") for key, profile in value.theme_options.items()
    }
    profiles[active_theme] = value.theme.model_dump(mode="json")
    theme = profiles[active_theme].copy()
    # When restoring the defaults, drop the previous override from the stored projection.
    return {
        **{key: item for key, item in original.items() if key != "upload_limits"},
        **value.site.model_dump(mode="json"),
        "hero_title": theme.pop("hero_title"),
        "hero_subtitle": theme.pop("hero_subtitle"),
        "hero_url": theme.pop("background_url") or None,
        "theme": theme,
        "theme_options": profiles,
        "extensions": value.extensions.model_dump(mode="json"),
        "shortcodes": [
            item.model_dump() for item in value.shortcodes if item.name.startswith("custom:")
        ],
    }
