"""Stable runtime SDK for trusted backend plugins described by plugin-index.json."""

from app.core.jobs.definitions import TaskDefinition
from app.core.jobs.execution import ResidentContext
from app.core.jobs.progress import task_progress
from app.core.plugins.assets import active_plugin_directories, asset_url, plugin_root
from app.core.plugins.business_events import BusinessEvent, BusinessRequest
from app.core.plugins.definition import Plugin, PluginRuntime, define_plugin
from app.core.plugins.frontend_identity import verify_frontend_node
from app.core.plugins.general_settings import GeneralSettings, read_backend_general_values
from app.core.plugins.media_events import MediaOperation
from app.core.plugins.media_uploads import (
    MediaUploadStep,
    UploadFailurePolicy,
    UploadStepResult,
    UploadStepStart,
)
from app.core.plugins.publication import PublicationContext, PublicationFailure
from app.core.plugins.registry import PluginRegistry
from app.core.plugins.route_runtime import PluginRequest, PluginRequestContext
from app.core.responses import JSONResponseFail, JSONResponseSuccess
from app.core.schemas import PublicModel, PublicResponse
from app.modules.captcha.providers import CaptchaProvider, verify_site_token
from app.modules.captcha.schemas import StoredProvider
from app.modules.notifications.definitions import NotificationEventDefinition
from app.modules.notifications.events import publish_event as publish_notification_event
from app.modules.notifications.platforms import (
    NotificationDeliveryRequest,
    NotificationDeliveryResult,
    NotificationPlatform,
)
from app.modules.settings.cache_event_schema import CacheEvent
from app.modules.settings.general_schemas import (
    GeneralComponent,
    GeneralMenu,
    GeneralMeta,
    GeneralPatch,
    GeneralSection,
)
from app.modules.shortcodes.schemas import ShortcodeParameter, ShortcodeSource

__all__ = [
    "active_plugin_directories",
    "asset_url",
    "plugin_root",
    "GeneralSettings",
    "read_backend_general_values",
    "GeneralComponent",
    "GeneralMenu",
    "GeneralMeta",
    "GeneralPatch",
    "GeneralSection",
    "PluginRequest",
    "PluginRequestContext",
    "JSONResponseSuccess",
    "JSONResponseFail",
    "PublicModel",
    "PublicResponse",
    "TaskDefinition",
    "task_progress",
    "ResidentContext",
    "NotificationDeliveryRequest",
    "NotificationDeliveryResult",
    "NotificationEventDefinition",
    "NotificationPlatform",
    "publish_notification_event",
    "CacheEvent",
    "BusinessEvent",
    "BusinessRequest",
    "MediaOperation",
    "MediaUploadStep",
    "UploadFailurePolicy",
    "UploadStepResult",
    "UploadStepStart",
    "CaptchaProvider",
    "Plugin",
    "PublicationContext",
    "PublicationFailure",
    "PluginRegistry",
    "PluginRuntime",
    "ShortcodeParameter",
    "ShortcodeSource",
    "StoredProvider",
    "define_plugin",
    "verify_site_token",
    "verify_frontend_node",
]
