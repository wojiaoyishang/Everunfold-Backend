"""Versioned settings for public CDN delivery."""

import re
from pathlib import PurePosixPath
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import AfterValidator, Field, HttpUrl

from app.core.schemas import PublicModel
from app.modules.settings.extensions_schemas import ExtensionPreferences

PLUGIN_ID = "core.cdn"
STORE_KEY = "cdn_config"
MANAGED_KEY = "_cdn_managed"
AUDIO_EXTENSIONS = frozenset({".aac", ".flac", ".m4a", ".mp3", ".oga", ".ogg", ".opus", ".wav"})


def cdn_prefix(value: str) -> str:
    if not value:
        return ""
    if not re.fullmatch(r"https://[a-zA-Z0-9.\-:\[\]]+(?:/[a-zA-Z0-9._~-]+)*/?", value):
        raise ValueError(
            "CDN addresses must be HTTPS prefixes without credentials or query strings"
        )
    parsed = urlsplit(value)
    if any(part in {".", ".."} for part in parsed.path.split("/")):
        raise ValueError("CDN paths cannot contain dot segments")
    HttpUrl(value)
    return value.rstrip("/")


Prefix = Annotated[str, Field(max_length=512), AfterValidator(cdn_prefix)]


class CdnMedia(PublicModel):
    images: Prefix = ""
    videos: Prefix = ""
    audio: Prefix = ""
    fonts: Prefix = ""
    attachments: Prefix = ""

    def for_asset(self, mime: str, object_key: str) -> str:
        group = mime.partition("/")[0]
        if group == "image":
            return self.images
        if group == "video":
            return self.videos
        if group == "audio" or (
            mime == "application/octet-stream"
            and PurePosixPath(object_key).suffix.lower() in AUDIO_EXTENSIONS
        ):
            return self.audio
        if group == "font":
            return self.fonts
        return self.attachments


class CdnFrontend(PublicModel):
    javascript: Prefix = ""
    css: Prefix = ""
    fonts: Prefix = ""
    images: Prefix = ""


class CdnSettings(PublicModel):
    enabled: bool = False
    media: CdnMedia = Field(default_factory=CdnMedia)
    frontend: CdnFrontend = Field(default_factory=CdnFrontend)


class CdnState(PublicModel):
    revision: int = Field(default=0, ge=0)
    settings: CdnSettings = Field(default_factory=CdnSettings)


class SaveCdnSettings(PublicModel):
    expected_revision: int = Field(ge=0)
    settings: CdnSettings


def configured_cdn(data: dict[str, Any]) -> CdnState:
    return CdnState.model_validate(data.get(STORE_KEY) or {})


def effective_cdn(data: dict[str, Any], extensions: ExtensionPreferences) -> CdnSettings | None:
    if not extensions.enables(PLUGIN_ID) and not data.get(MANAGED_KEY):
        return None
    settings = configured_cdn(data).settings
    return settings if settings.enabled else None


def frontend_cdn(data: dict[str, Any], extensions: ExtensionPreferences) -> CdnFrontend | None:
    settings = effective_cdn(data, extensions)
    if settings and any(settings.frontend.model_dump().values()):
        return settings.frontend
    return None
