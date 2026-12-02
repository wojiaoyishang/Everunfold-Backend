"""Post-storage upload steps provided by trusted backend plugins."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.config import Settings
    from app.modules.media.models import MediaAsset

type UploadFailurePolicy = Literal["continue", "rollback"]


@dataclass(frozen=True)
class UploadStepStart:
    payload: dict[str, Any] = field(default_factory=dict)
    failure_policy: UploadFailurePolicy | None = None
    total: int | None = None
    message: str = ""


@dataclass(frozen=True)
class UploadStepResult:
    state: Literal["pending", "succeeded", "failed"]
    completed: int | None = None
    total: int | None = None
    message: str = ""


type Start = Callable[["AsyncSession", "MediaAsset", "Settings"], Awaitable[UploadStepStart | None]]
type Check = Callable[
    ["AsyncSession", "MediaAsset", "Settings", dict[str, Any]], Awaitable[UploadStepResult]
]
type Cleanup = Callable[
    ["AsyncSession", "MediaAsset", "Settings", dict[str, Any], bool], Awaitable[None]
]


@dataclass(frozen=True)
class MediaUploadStep:
    id: str
    label: str
    start: Start
    check: Check
    cleanup: Cleanup
    failure_policy: UploadFailurePolicy | Callable[["Settings"], UploadFailurePolicy]
    timeout_seconds: int = 600
    order: int = 100
    start_reused: Start | None = None
