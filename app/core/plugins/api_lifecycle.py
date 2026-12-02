"""Run per-process lifecycle hooks for registered, enabled builds in dependency order."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.i18n import i18n
from app.core.plugins.definition import PluginRuntime
from app.core.plugins.loader import LoadedPlugin, PluginCatalog
from app.core.plugins.route_runtime import LivePluginRoutes
from app.core.plugins.state import plugin_availability
from app.modules.content.models import SiteSettings

logger = logging.getLogger(__name__)


class ApiPluginLifecycle:
    def __init__(
        self, catalog: PluginCatalog, context: PluginRuntime, routes: LivePluginRoutes
    ) -> None:
        self.catalog, self.context = catalog, context
        self.running: dict[str, LoadedPlugin] = {}
        self.lock = asyncio.Lock()
        self.routes = routes
        self.installed = {plugin.info.id for plugin in catalog.plugins}
        self.unavailable: set[str] = set()

    def _publish(self) -> None:
        self.routes.publish(self.running.values())
        i18n.replace_plugin_locales(self.running.values())

    async def _start(self, plugin: LoadedPlugin) -> None:
        self.routes.prepare(plugin)
        try:
            await plugin.definition.startup(self.context)
        except BaseException:
            await plugin.definition.shutdown(self.context)
            raise
        self.running[plugin.info.id] = plugin

    async def _stop(self, key: str) -> None:
        plugin = self.running.pop(key)
        try:
            await plugin.definition.shutdown(self.context)
        except Exception:
            logger.exception("Could not stop plugin %s", key)

    async def refresh(self) -> None:
        runtime = self.context.runtime
        if runtime is None:
            return
        async with self.lock:
            try:
                async with asyncio.timeout(2), runtime.database.session_factory() as session:
                    data = await session.scalar(
                        select(SiteSettings.data).where(SiteSettings.id == 1)
                    )
            except (OSError, TimeoutError, SQLAlchemyError):
                # Retry after a storage outage; never infer activation from installed files.
                return
            state = plugin_availability(data or {}, self.catalog)
            active = state.ready
            previous = tuple(self.running)
            for key in reversed(previous):
                if key not in active:
                    await self._stop(key)
            for identity, plugin in active.items():
                if identity in self.running or not all(
                    dep in self.running for dep in plugin.info.requires
                ):
                    continue
                try:
                    await self._start(plugin)
                except Exception:
                    logger.exception("Could not start plugin %s", identity)
            self.unavailable = state.enabled - self.running.keys()
            if tuple(self.running) != previous:
                # Stable dependency order even after an earlier sibling is re-enabled.
                self.running = {k: active[k] for k in active if k in self.running}
                self._publish()

    async def watch(self) -> None:
        while True:
            await asyncio.sleep(5)
            try:
                await self.refresh()
            except Exception:
                logger.exception("Could not refresh plugin lifecycle")

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        if not self.catalog.plugins or self.context.runtime is None:
            yield
            return
        task = None
        try:
            await self.refresh()
            task = asyncio.create_task(self.watch())
            yield
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            for key in reversed(tuple(self.running)):
                await self._stop(key)
            self._publish()
