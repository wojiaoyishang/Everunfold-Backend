"""Media mirror configuration shared by the settings API and delivery worker."""

import re
from typing import Any, Literal, TypedDict

from pydantic import Field

from app.core.config import MediaMirrorConfig
from app.core.schemas import PublicModel

MIRROR_SETTINGS_KEY = "_media_mirror"
MIRROR_SENDER = "core.media-mirror-sender"
MANAGED_TOKEN = re.compile(r"EVERUNFOLD_MEDIA_MIRROR_[A-Z0-9_]+_TOKEN")
MIRROR_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]{32,256}=*")
PREFIX_SEGMENT = re.compile(r"[A-Za-z0-9._~-]{1,160}")
RESERVED_PREFIX_ROOTS = {
    "account",
    "admin",
    "api",
    "archives",
    "article",
    "atom.xml",
    "categories",
    "category",
    "favicon.ico",
    "feed.xml",
    "glossary",
    "health",
    "internal",
    "login",
    "logs",
    "metrics",
    "robots.txt",
    "search",
    "sitemap.xml",
    "ss",
    "tag",
    "tags",
    "v1",
}


class MediaMirrorNodeStatus(TypedDict):
    pending: int
    failed: int
    last_success_at: str | None
    errors: dict[str, int]


class SaveMediaMirrorSettings(PublicModel):
    expected_revision: int = Field(ge=0, strict=True)
    settings: MediaMirrorConfig


class StoredMediaMirrorSettings(PublicModel):
    revision: int = Field(ge=0, strict=True)
    settings: MediaMirrorConfig


class MediaMirrorSettingsState(StoredMediaMirrorSettings):
    source: Literal["deployment", "admin"]
    sender_enabled: bool
    available_nodes: list[str]
    statuses: dict[str, MediaMirrorNodeStatus]
    token_configured: dict[str, bool]


def configured_media_mirror(
    data: dict[str, Any], deployment: MediaMirrorConfig
) -> StoredMediaMirrorSettings:
    stored = data.get(MIRROR_SETTINGS_KEY)
    if stored is None:
        return StoredMediaMirrorSettings(revision=0, settings=deployment)
    return StoredMediaMirrorSettings.model_validate(stored)


def valid_mirror_token(value: str) -> bool:
    return len(value) <= 256 and MIRROR_TOKEN.fullmatch(value) is not None


def valid_mirror_public_prefix(value: str | None) -> str | None:
    if not value:
        return value
    parts = value[1:].split("/")
    if (
        not value.startswith("/")
        or any(not PREFIX_SEGMENT.fullmatch(part) or part in {".", ".."} for part in parts)
        or parts[0].startswith("_")
        or parts[0].lower() in RESERVED_PREFIX_ROOTS
    ):
        raise ValueError("请输入不与站点路由冲突的绝对访问前缀，如 /uploads")
    return value
