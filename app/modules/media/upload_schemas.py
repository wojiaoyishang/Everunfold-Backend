"""Public status of an actor's upload; no item is exposed before it is usable."""

from typing import Literal
from uuid import UUID

from pydantic import Field

from app.core.schemas import PublicModel

MIB = 1024 * 1024
MAX_UPLOAD_MB = 128
MAX_ICON_MB = 4
MAX_ENCODED_ICON = ((MAX_ICON_MB * MIB + 2) // 3) * 4


class MediaUploadLimits(PublicModel):
    file_mb: int = Field(default=128, strict=True, ge=1, le=MAX_UPLOAD_MB)
    video_mb: int = Field(default=128, strict=True, ge=1, le=MAX_UPLOAD_MB)
    image_mb: int = Field(default=20, strict=True, ge=1, le=MAX_UPLOAD_MB)
    font_mb: int = Field(default=20, strict=True, ge=1, le=MAX_UPLOAD_MB)
    svg_mb: int = Field(default=1, strict=True, ge=1, le=MAX_ICON_MB)
    icon_mb: int = Field(default=1, strict=True, ge=1, le=MAX_ICON_MB)

    def stream_max_mb(self, purpose: str) -> int:
        if purpose == "icon":
            return self.icon_mb
        if purpose == "font":
            return self.font_mb
        return max(self.file_mb, self.video_mb, self.image_mb, self.font_mb, self.svg_mb)


DEFAULT_UPLOAD_LIMITS = MediaUploadLimits()


type UploadState = Literal["processing", "ready", "failed"]
type UploadStepState = Literal["pending", "running", "succeeded", "failed", "warning", "skipped"]


class UploadStatusQuery(PublicModel):
    upload_id: UUID
    client_file_read: Literal["ready", "unreadable"] | None = None
    client_upload_phase: Literal["file_read", "transfer", "awaiting_receipt"] | None = None
    client_sent_bytes: int | None = Field(default=None, ge=0, le=MAX_UPLOAD_MB * MIB)
    client_file_bytes: int | None = Field(default=None, ge=0, le=MAX_UPLOAD_MB * MIB)
    client_read_error: Literal["not_readable", "not_found", "other"] | None = None


class UploadStepLabel(PublicModel):
    id: str
    label: str


class MediaUploadOptions(MediaUploadLimits):
    plugin_steps: list[UploadStepLabel] = Field(default_factory=list)


class UploadProgressStep(UploadStepLabel):
    status: UploadStepState
    failure_policy: Literal["continue", "rollback"] | None = None
    completed: int | None = Field(default=None, ge=0)
    total: int | None = Field(default=None, ge=0)
    message: str = Field(default="", max_length=300)


class UploadStatus[Item](PublicModel):
    upload_id: UUID
    status: UploadState
    steps: list[UploadProgressStep]
    item: Item | None = None
    message: str = Field(default="", max_length=300)
