"""Immutable program dictionaries and isolated, explicitly overridable locales."""

import json
import logging
import re
import tomllib
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.core.plugins.loader import LoadedPlugin

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.locales import (
    DEFAULT_LOCALE,
    LOCALES,
    Locale,
    request_locale,
    resolve_locale,
)

logger = logging.getLogger(__name__)
placeholder_pattern = re.compile(r"(?<!\{)\{([^{}]+)\}(?!\})")
current_locale: ContextVar[str] = ContextVar("site_locale", default=DEFAULT_LOCALE)
current_fallback_locale: ContextVar[Locale] = ContextVar(
    "site_fallback_locale", default=DEFAULT_LOCALE
)


class I18n:
    def __init__(self) -> None:
        self._catalogs: dict[str, Any] = {}
        self._base: dict[str, dict[str, str]] = {}
        self._plugin_builds: tuple[tuple[str, str], ...] = ()
        self._source_keys: dict[str, str] = {}
        self._overrides: dict[str, Mapping[str, Mapping[str, str]]] = {}

    def load(self) -> None:
        if self._catalogs:
            return
        root = Path(__file__).resolve().parents[1]
        owners = [("core", root / "locales")]
        for manifest in sorted((root / "modules").glob("*/manifest.toml")):
            with manifest.open("rb") as stream:
                meta = tomllib.load(stream)
            owners.append((meta["id"], manifest.parent / "locales"))
        catalogs: dict[str, dict[str, str]] = {locale: {} for locale in LOCALES}
        for namespace, folder in owners:
            for locale in LOCALES:
                path = folder / f"{locale}.json"
                if not path.exists():
                    continue
                for key, value in json.loads(path.read_text(encoding="utf-8")).items():
                    full = f"{namespace}.{key}"
                    if full in catalogs[locale] or not isinstance(value, str):
                        raise RuntimeError("Invalid or duplicate translation key")
                    catalogs[locale][full] = value
        self._base = catalogs
        self._set_catalogs(catalogs)

    def replace_plugin_locales(self, plugins: Iterable["LoadedPlugin"]) -> None:
        self.load()
        active = [item for item in plugins if item.locales]
        builds = tuple((item.info.id, item.info.build) for item in active)
        if builds == self._plugin_builds:
            return
        catalogs = {locale: dict(messages) for locale, messages in self._base.items()}
        for plugin in active:
            additions = {
                locale: {
                    f"{plugin.info.id}.{key}": value
                    for key, value in plugin.locales.get(locale, {}).items()
                }
                for locale in LOCALES
            }
            if any(
                catalogs[locale].keys() & messages.keys() for locale, messages in additions.items()
            ):
                logger.warning("Ignoring conflicting translation catalog from %s", plugin.info.id)
                continue
            for locale, messages in additions.items():
                catalogs[locale].update(messages)
        self._set_catalogs(catalogs)
        self._plugin_builds = builds

    def _set_catalogs(self, catalogs: dict[str, dict[str, str]]) -> None:
        self._source_keys = {value: key for key, value in catalogs[DEFAULT_LOCALE].items()}
        self._catalogs = {key: MappingProxyType(value) for key, value in catalogs.items()}

    def t(self, key: str, *, locale: str | None = None, **params: object) -> str:
        self.load()
        selected = locale or current_locale.get()
        fallback = resolve_locale(locale) if locale else current_fallback_locale.get()
        candidates = [
            self._overrides.get("backend", {}).get(selected, {}).get(key),
            self._catalogs.get(selected, {}).get(key),
        ]
        if fallback != selected:
            candidates.append(self._catalogs.get(fallback, {}).get(key))
        value = next(
            (
                candidate
                for candidate in candidates
                if isinstance(candidate, str) and candidate.strip()
            ),
            None,
        )
        if value is None:
            logger.warning("missing_translation key=%s locale=%s", key, selected)
            value = self._catalogs.get(DEFAULT_LOCALE, {}).get(key, key)
        if not params:
            return str(value)

        def replace(match: re.Match[str]) -> str:
            field = match.group(1)
            if not field.isidentifier() or field not in params:
                logger.warning(
                    "missing_translation_parameter key=%s locale=%s field=%s",
                    key,
                    selected,
                    field,
                )
                return match.group(0)
            parameter = params[field]
            if not isinstance(parameter, (str, int, float, bool, type(None))):
                logger.warning(
                    "invalid_translation_parameter key=%s locale=%s field=%s",
                    key,
                    selected,
                    field,
                )
                return match.group(0)
            return str(parameter)

        return placeholder_pattern.sub(replace, str(value))

    def replace_overrides(self, scope: str, values: dict[str, dict[str, str]]) -> None:
        self._overrides[scope] = MappingProxyType(
            {locale: MappingProxyType(messages.copy()) for locale, messages in values.items()}
        )

    def source_key(self, source: str) -> str | None:
        self.load()
        return self._source_keys.get(source)

    def message(self, source: str) -> str:
        """Legacy static messages map to registered keys, never database/user text."""
        key = self.source_key(source)
        return self.t(key) if key else source

    def catalog(self) -> dict[str, dict[str, str]]:
        """Return a copy of registered program messages for administrative overrides."""
        self.load()
        return {
            key: {
                locale: messages[key]
                for locale, messages in self._catalogs.items()
                if key in messages
            }
            for key in self._catalogs.get(DEFAULT_LOCALE, {})
        }


i18n = I18n()


class LocaleMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        requested = request_locale(headers.get("X-Site-Locale"))
        fallback = resolve_locale(headers.get("X-Site-UI-Locale") or headers.get("Accept-Language"))
        locale = requested or fallback
        token = current_locale.set(locale)
        fallback_token = current_fallback_locale.set(fallback)
        scope.setdefault("state", {})["locale"] = locale

        async def localized_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                response = MutableHeaders(scope=message)
                response["Content-Language"] = locale
                response.append("Vary", "X-Site-Locale, X-Site-UI-Locale, Accept-Language")
            await send(message)

        try:
            await self.app(scope, receive, localized_send)
        finally:
            current_locale.reset(token)
            current_fallback_locale.reset(fallback_token)
