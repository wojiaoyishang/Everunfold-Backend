"""Function and class plugins share one lifecycle and declaration interface."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from app.core.monitor_metrics import PluginMetric
    from app.core.plugins.registry import PluginRegistry
    from app.core.runtime import Runtime


@dataclass(frozen=True)
class PluginRuntime:
    role: Literal["api"]
    runtime: "Runtime | None"


class Plugin:
    def setup(self, registry: "PluginRegistry") -> None:
        """Contribute definitions synchronously, without request state or external I/O."""

    async def startup(self, context: PluginRuntime) -> None:
        """Initialize process resources; activation is checked separately per operation."""

    async def shutdown(self, context: PluginRuntime) -> None:
        """Release process resources, including after a partially failed startup."""

    async def metrics(self, context: PluginRuntime) -> tuple["PluginMetric", ...]:
        """Return bounded metric snapshots for an enabled plugin, without exposing a route."""
        return ()


class _FunctionPlugin(Plugin):
    def __init__(
        self,
        setup: Callable[["PluginRegistry"], None],
        startup: Callable[[PluginRuntime], Awaitable[None]] | None,
        shutdown: Callable[[PluginRuntime], Awaitable[None]] | None,
    ) -> None:
        self._setup, self._startup, self._shutdown = setup, startup, shutdown

    def setup(self, registry: "PluginRegistry") -> None:
        return self._setup(registry)

    async def startup(self, context: PluginRuntime) -> None:
        if self._startup:
            await self._startup(context)

    async def shutdown(self, context: PluginRuntime) -> None:
        if self._shutdown:
            await self._shutdown(context)


def define_plugin(
    *,
    setup: Callable[["PluginRegistry"], None],
    startup: Callable[[PluginRuntime], Awaitable[None]] | None = None,
    shutdown: Callable[[PluginRuntime], Awaitable[None]] | None = None,
) -> Plugin:
    return _FunctionPlugin(setup, startup, shutdown)
