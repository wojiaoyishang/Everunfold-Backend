"""Media mirror configuration shared by the settings API and delivery worker."""

import re
from datetime import datetime
from typing import Literal, TypedDict
from uuid import UUID

from pydantic import Field, field_validator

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


LegacyMirrorReadiness = Literal[
    "node_disabled",
    "unpaired",
    "credential_missing",
    "not_installed",
    "deployment_denied",
    "disabled",
    "awaiting_receiver",
    "ready",
]
MirrorReadiness = Literal[
    LegacyMirrorReadiness, "receiver_upgrade_required", "receiver_config_error"
]
MediaMirrorView = Literal["configuration"]


class MediaMirrorReceiverSettings(PublicModel):
    receive_directory: str = Field(default="", max_length=160)
    public_prefix: str | None = Field(default=None, max_length=512)

    @field_validator("receive_directory")
    @classmethod
    def relative_directory(cls, value: str) -> str:
        if value and any(
            not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", part)
            or re.fullmatch(r"con|prn|aux|nul|com[0-9]|lpt[0-9]", part, re.I)
            for part in value.split("/")
        ):
            raise ValueError("请输入安全的相对接收目录")
        return value

    @field_validator("public_prefix")
    @classmethod
    def resource_path(cls, value: str | None) -> str | None:
        return valid_mirror_public_prefix(value)


class MediaMirrorSenderSettings(PublicModel):
    uploads_path: str
    request_timeout_seconds: int
    max_attempts: int
    batch_size: int


class _MediaMirrorNodeState(PublicModel):
    node_id: NodeId
    receiver_enabled: bool
    policy_revision: int
    build: str | None
    scan_pending: bool
    queue: MediaMirrorNodeStatus
    connection: Literal["not_checked", "online", "unreachable", "rejected"] = "not_checked"


class MediaMirrorLegacyNode(_MediaMirrorNodeState):
    readiness: LegacyMirrorReadiness

    @classmethod
    def from_node(cls, node: "MediaMirrorNode") -> "MediaMirrorLegacyNode":
        readiness = node.readiness
        if readiness == "receiver_upgrade_required" or readiness == "receiver_config_error":
            readiness = "awaiting_receiver"
        return cls(
            node_id=node.node_id,
            receiver_enabled=node.receiver_enabled,
            policy_revision=node.policy_revision,
            build=node.build,
            scan_pending=node.scan_pending,
            queue=node.queue,
            connection=node.connection,
            readiness=readiness,
        )


class MediaMirrorNode(_MediaMirrorNodeState):
    readiness: MirrorReadiness
    receiver_settings: MediaMirrorReceiverSettings
    paths_configurable: bool


class _MediaMirrorSettingsState(PublicModel):
    revision: int
    source_epoch: UUID
    sender_enabled: bool
    sender_available: bool
    delivery_enabled: bool


class MediaMirrorLegacySettingsState(_MediaMirrorSettingsState):
    nodes: list[MediaMirrorLegacyNode]


class MediaMirrorSettingsState(_MediaMirrorSettingsState):
    sender_settings: MediaMirrorSenderSettings
    nodes: list[MediaMirrorNode]

    def legacy_status(self) -> MediaMirrorLegacySettingsState:
        return MediaMirrorLegacySettingsState(
            revision=self.revision,
            source_epoch=self.source_epoch,
            sender_enabled=self.sender_enabled,
            sender_available=self.sender_available,
            delivery_enabled=self.delivery_enabled,
            nodes=[MediaMirrorLegacyNode.from_node(node) for node in self.nodes],
        )


class MediaMirrorFullSyncProgress(PublicModel):
    id: UUID
    status: Literal["queued", "running", "completed", "partial", "cancelled"]
    total: int = Field(ge=0)
    queued: int = Field(ge=0)
    confirmed: int = Field(ge=0)
    failed: int = Field(ge=0)
    skipped: int = Field(ge=0)
    pending: int = Field(ge=0)
    errors: dict[str, int]
    started_at: datetime
    finished_at: datetime | None


class MediaMirrorProgressNode(MediaMirrorNode):
    full_sync: MediaMirrorFullSyncProgress | None
    default_receive_directory: str | None
    effective_receive_directory: str | None


class MediaMirrorProgressState(_MediaMirrorSettingsState):
    sender_settings: MediaMirrorSenderSettings
    nodes: list[MediaMirrorProgressNode] = Field(min_length=1, max_length=1)


class MediaMirrorConfigurationQuery(PublicModel):
    view: MediaMirrorView


class SyncMediaMirror(PublicModel):
    source_epoch: UUID
    expected_revision: int = Field(ge=1)


class StartMediaMirrorFullSync(SyncMediaMirror):
    request_id: UUID


class MediaMirrorSyncReceipt(PublicModel):
    node_id: NodeId
    status: Literal["queued"]
    requeued: int


class MediaMirrorFullSyncReceipt(PublicModel):
    node_id: NodeId
    created: bool
    progress: MediaMirrorFullSyncProgress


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
