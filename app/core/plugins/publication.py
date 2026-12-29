"""Publication callbacks run after commit, under a durable, renewable delivery attempt."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from inspect import iscoroutinefunction
from typing import Literal

from app.core.config import Settings
from app.modules.settings.cache_event_schema import CacheEvent

type Phase = Literal["committed", "withdrawn", "synced"]
type Reporter = Callable[[str, int, int], Awaitable[None]]


@dataclass(frozen=True)
class PublicationContext:
    event: CacheEvent
    phase: Phase
    settings: Settings
    progress: Reporter


class PublicationFailure(Exception):
    """A short public message only. Do not pass upstream responses or secrets."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class PublicationStep:
    phase: Phase
    title: str
    handler: Callable[[PublicationContext], Awaitable[None]]


class PublicationRegistry:
    def __init__(self, check: Callable[[], None]) -> None:
        self._check = check
        self.steps: dict[str, PublicationStep] = {}

    def register(
        self, phase: Phase, title: str, handler: Callable[[PublicationContext], Awaitable[None]]
    ) -> None:
        self._check()
        if (
            phase not in ("committed", "withdrawn", "synced")
            or phase in self.steps
            or not iscoroutinefunction(handler)
            or not 1 <= len(title.strip()) <= 64
        ):
            raise ValueError("Expected one named async publication step per phase and plugin")
        self.steps[phase] = PublicationStep(phase, title.strip(), handler)
