"""Private cache maintenance and per-content receipt status."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field

from app.core.schemas import PublicModel
from app.modules.content.schemas import ContentKind

type ContentCacheStatus = Literal[
    "disabled",
    "not_configured",
    "not_published",
    "unqueued",
    "pending",
    "retrying",
    "failed",
    "applied",
]


class ContentCacheTarget(PublicModel):
    id: UUID
    kind: ContentKind


class ContentCacheCommand(ContentCacheTarget):
    action: Literal["clear", "resync"]


class ContentCacheNode(PublicModel):
    node_id: str
    state: ContentCacheStatus
    acknowledged_revision: int | None = None
    acknowledged_at: datetime | None = None
    error: str | None = None


class ContentCacheState(PublicModel):
    published: bool
    manageable: bool
    nodes: list[ContentCacheNode]


class WorkflowQuery(PublicModel):
    id: UUID
    kind: Literal["article", "shuoshuo", "page", "glossary"]
    workflow_id: UUID | None = None
    step: str | None = Field(default=None, max_length=128)


class WorkflowStep(PublicModel):
    id: str
    title: str
    status: Literal["waiting", "running", "retrying", "failed", "delivered", "skipped"]
    message: str
    completed: int
    total: int


class PublicationWorkflow(PublicModel):
    workflow_id: UUID
    revision: int
    nodes: list[ContentCacheNode]
    steps: list[WorkflowStep]
    can_retry: bool


class PublicationReceiptQuery(PublicModel):
    ids: list[UUID] = Field(min_length=1, max_length=50)


class PublicationReceipt(PublicModel):
    id: UUID
    published_revision: int
    published: bool
    total: int
    applied: int
    pending: int
    failed: int
    not_configured: int
    nodes: list[ContentCacheNode] | None = None


class PublicationReceipts(PublicModel):
    items: list[PublicationReceipt]
