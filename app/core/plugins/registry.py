"""Scoped setup APIs. Registrations are validated before publishing a complete catalog."""

import inspect
import re
from collections.abc import Mapping
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter

from app.core.jobs.definitions import TaskDefinition
from app.core.plugins.business_events import BusinessHandler
from app.core.plugins.media_events import MediaEventHandler
from app.core.plugins.media_uploads import MediaUploadStep
from app.core.plugins.routes import RouteRegistry
from app.modules.captcha.providers import CaptchaProvider
from app.modules.notifications.definitions import NotificationEventDefinition
from app.modules.notifications.platforms import NotificationPlatform
from app.modules.settings.cache_event_schema import CacheEventHandler
from app.modules.shortcodes.compiler import compile_shortcode
from app.modules.shortcodes.schemas import ShortcodeItem, ShortcodeSource


class ShortcodeRegistry:
    def __init__(self, owner: "PluginRegistry") -> None:
        self._owner = owner
        self._items: list[ShortcodeItem] = []

    def register(
        self, source: ShortcodeSource, *, identity: str | None = None, revision: int = 1
    ) -> None:
        self._owner.check_open()
        source = ShortcodeSource.model_validate(source.model_dump())
        if source.name.startswith("custom:"):
            raise ValueError("custom: is reserved for user-authored shortcodes")
        key = (
            str(UUID(identity))
            if identity
            else str(
                uuid5(NAMESPACE_URL, f"everunfold:plugin:{self._owner.id}:shortcode:{source.name}")
            )
        )
        compiled = compile_shortcode(source, key, revision, plugin_id=self._owner.id)
        self._items.append(
            ShortcodeItem(
                id=key,
                origin="backend",
                editable=False,
                revision=revision,
                applied_revision=revision,
                archived=False,
                source=source,
                compiled=compiled,
            )
        )


class CaptchaRegistry:
    def __init__(self, owner: "PluginRegistry") -> None:
        self._owner = owner
        self._items: list[CaptchaProvider] = []

    def register(self, provider: CaptchaProvider) -> None:
        self._owner.check_open()
        if (
            not isinstance(provider, CaptchaProvider)
            or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,99}", provider.id)
            or provider.id == "local"
            or not provider.title.strip()
            or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.:-]{0,127}", provider.widget)
            or not inspect.iscoroutinefunction(provider.verify)
        ):
            raise ValueError(f"Invalid CAPTCHA provider: {getattr(provider, 'id', None)}")
        self._items.append(provider)


class LocaleRegistry:
    def __init__(self, owner: "PluginRegistry") -> None:
        self._owner = owner
        self._items: dict[str, dict[str, str]] = {}

    def register(self, locale: str, messages: Mapping[str, str]) -> None:
        self._owner.check_open()
        if not re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", locale):
            raise ValueError("Invalid plugin locale")
        existing = self._items.setdefault(locale, {})
        for key, value in messages.items():
            if (
                not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]{0,127}", key)
                or not isinstance(value, str)
                or key in existing
            ):
                raise ValueError(f"Invalid or duplicate plugin translation: {locale}.{key}")
            existing[key] = value


class TaskRegistry:
    def __init__(self, owner: "PluginRegistry") -> None:
        from app.core.jobs.definitions import TaskDefinition

        self.owner = owner
        self.items: list[TaskDefinition] = []

    def register(self, definition: "TaskDefinition") -> None:
        self.owner.check_open()
        if not definition.id.startswith(self.owner.id + ".") or any(
            x.id == definition.id for x in self.items
        ):
            raise ValueError(f"Task ID must be unique within its plugin namespace: {definition.id}")
        self.items.append(definition)


class NotificationRegistry:
    def __init__(self, owner: "PluginRegistry") -> None:
        self.owner = owner
        self.items: list[NotificationPlatform] = []
        self.events: list[NotificationEventDefinition] = []

    def register(self, platform: NotificationPlatform) -> None:
        self.owner.check_open()
        if (
            not isinstance(platform, NotificationPlatform)
            or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,119}", platform.id)
            or platform.id in {"in-app", "email"}
            or not platform.title.strip()
            or not inspect.iscoroutinefunction(platform.deliver)
            or any(item.id == platform.id for item in self.items)
        ):
            raise ValueError(f"Invalid notification platform: {getattr(platform, 'id', None)}")
        self.items.append(platform)

    def register_event(self, definition: NotificationEventDefinition) -> None:
        self.owner.check_open()
        if (
            not isinstance(definition, NotificationEventDefinition)
            or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,119}", definition.id)
            or not definition.id.startswith(self.owner.id + ".")
            or definition.id == self.owner.id + "."
            or definition.id.split(".", 1)[0]
            in {"account", "security", "comment", "content", "settings"}
            or not 0 < len(definition.title.strip()) <= 120
            or len(definition.description) > 500
            or definition.recipient_mode not in {"configurable", "subject", "admins"}
            or definition.delivery_mode != "notification"
            or definition.requires_code
            or not isinstance(definition.variables, tuple)
            or len(definition.variables) > 32
            or len(set(definition.variables)) != len(definition.variables)
            or any(item.id == definition.id for item in self.events)
        ):
            raise ValueError(
                "Invalid or duplicate notification event in plugin namespace: "
                f"{getattr(definition, 'id', None)}"
            )
        for key in definition.variables:
            if (
                not re.fullmatch(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*){0,3}", key)
                or len(key) > 120
                or key.split(".", 1)[0] in {"event", "site", "recipient", "mail", "verification"}
                or any(other.startswith(key + ".") for other in definition.variables)
            ):
                raise ValueError(f"Invalid notification event variable: {definition.id} ({key})")
        self.events.append(definition)


class CacheEventRegistry:
    def __init__(self, owner: "PluginRegistry") -> None:
        self.owner = owner
        self.handler: CacheEventHandler | None = None

    def register(self, handler: CacheEventHandler) -> None:
        self.owner.check_open()
        if self.handler is not None or not inspect.iscoroutinefunction(handler):
            raise ValueError("Register one async cache event handler per plugin")
        self.handler = handler


class BusinessEventRegistry:
    def __init__(self, owner: "PluginRegistry") -> None:
        self.owner = owner
        self.handler: BusinessHandler | None = None

    def register(self, handler: BusinessHandler) -> None:
        self.owner.check_open()
        if (
            self.handler is not None
            or not callable(handler)
            or inspect.iscoroutinefunction(handler)
            or inspect.iscoroutinefunction(type(handler).__call__)
        ):
            raise ValueError("Register one synchronous business event handler per plugin")
        self.handler = handler


class MediaEventRegistry:
    def __init__(self, owner: "PluginRegistry") -> None:
        self.owner = owner
        self.handler: MediaEventHandler | None = None

    def register(self, handler: MediaEventHandler) -> None:
        self.owner.check_open()
        if self.handler is not None or not inspect.iscoroutinefunction(handler):
            raise ValueError("Register one async media event handler per plugin")
        self.handler = handler


class MediaUploadRegistry:
    def __init__(self, owner: "PluginRegistry") -> None:
        self.owner = owner
        self.items: list[MediaUploadStep] = []

    def register(self, step: MediaUploadStep) -> None:
        self.owner.check_open()
        if (
            not isinstance(step, MediaUploadStep)
            or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", step.id)
            or any(item.id == step.id for item in self.items)
            or not 0 < len(step.label.strip()) <= 120
            or (
                not callable(step.failure_policy)
                and step.failure_policy not in {"continue", "rollback"}
            )
            or not 1 <= step.timeout_seconds <= 3600
            or (
                step.start_reused is not None and not inspect.iscoroutinefunction(step.start_reused)
            )
            or not all(
                inspect.iscoroutinefunction(func) for func in (step.start, step.check, step.cleanup)
            )
        ):
            raise ValueError(f"Invalid or duplicate media upload step: {getattr(step, 'id', None)}")
        self.items.append(step)


class PluginRegistry:
    def __init__(self, identity: str) -> None:
        self.id = identity
        self._open = True
        from app.core.plugins.general_settings import GeneralSettingsRegistry

        self.general_settings = GeneralSettingsRegistry(self.check_open)
        self.shortcodes = ShortcodeRegistry(self)
        self.captcha = CaptchaRegistry(self)
        self.locales = LocaleRegistry(self)
        self.tasks = TaskRegistry(self)
        self.router = APIRouter()
        self.routes = RouteRegistry(self)
        self.notifications = NotificationRegistry(self)
        from app.core.plugins.publication import PublicationRegistry

        self.publication = PublicationRegistry(self.check_open)
        self.cache_events = CacheEventRegistry(self)
        self.business_events = BusinessEventRegistry(self)
        self.media_events = MediaEventRegistry(self)
        self.media_uploads = MediaUploadRegistry(self)

    def check_open(self) -> None:
        if not self._open:
            raise RuntimeError(f"Plugin setup has finished: {self.id}")

    def close(self) -> None:
        self._open = False
