"""Media mirror configuration shared by the settings API and delivery worker."""

import re
from typing import Literal, TypedDict
from uuid import UUID

from pydantic import Field

from app.core.schemas import PublicModel
from app.modules.settings.node_registry import NodeId

MIRROR_SENDER = "core.media-mirror-sender"
MIRROR_RECEIVER = "core.media-mirror"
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


MirrorReadiness = Literal[
    "node_disabled",
    "unpaired",
    "credential_missing",
    "not_installed",
    "deployment_denied",
    "disabled",
    "awaiting_receiver",
    "ready",
]


class MediaMirrorNode(PublicModel):
    node_id: NodeId
    receiver_enabled: bool
    readiness: MirrorReadiness
    policy_revision: int
    build: str | None
    scan_pending: bool
    queue: MediaMirrorNodeStatus
    connection: Literal["not_checked", "online", "unreachable", "rejected"] = "not_checked"


class MediaMirrorSettingsState(PublicModel):
    revision: int
    source_epoch: UUID
    sender_enabled: bool
    sender_available: bool
    delivery_enabled: bool
    nodes: list[MediaMirrorNode]


class SyncMediaMirror(PublicModel):
    source_epoch: UUID
    expected_revision: int = Field(ge=1)


class MediaMirrorSyncReceipt(PublicModel):
    node_id: NodeId
    status: Literal["queued"]
    requeued: int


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
