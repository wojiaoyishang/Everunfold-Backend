"""Public status of an actor's upload; no item is exposed before it is usable."""

from typing import Literal
from uuid import UUID

from pydantic import Field

from app.core.schemas import PublicModel

type UploadState = Literal["processing", "ready", "failed"]
type UploadStepState = Literal["pending", "running", "succeeded", "failed", "warning", "skipped"]


class UploadStatusQuery(PublicModel):
    upload_id: UUID


class UploadProgressStep(PublicModel):
    id: str
    label: str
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
