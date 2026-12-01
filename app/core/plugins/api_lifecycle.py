"""Run per-process lifecycle hooks for registered, enabled builds in dependency order."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.plugins.definition import PluginRuntime
from app.core.plugins.loader import LoadedPlugin, PluginCatalog
from app.core.plugins.route_runtime import available
from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings

logger = logging.getLogger(__name__)


class ApiPluginLifecycle:
    def __init__(self, catalog: PluginCatalog, context: PluginRuntime) -> None:
        self.catalog, self.context = catalog, context
        self.running: dict[str, LoadedPlugin] = {}
        self.lock = asyncio.Lock()
        self.hooks = tuple(
            item
            for item in catalog.plugins
            if item.runtime_manifest is None or item.runtime_manifest.get("lifecycle")
        )
        self.by_id = {item.info.id: item for item in catalog.plugins}

    async def _start(self, owner: LoadedPlugin) -> None:
        if owner not in self.hooks or owner.info.id in self.running:
            return
        plugin = owner.resolve()
        try:
            await plugin.definition.startup(self.context)
        except BaseException:
            await plugin.definition.shutdown(self.context)
            raise
        self.running[owner.info.id] = plugin

    async def ensure(self, owner: LoadedPlugin) -> None:
        # A just-enabled plugin can receive a request before the next periodic refresh.
        if not self.hooks:
            return
        async with self.lock:
            pending, required = [owner.info.id], set()
            while pending:
                key = pending.pop()
                if key not in required:
                    required.add(key)
                    pending.extend(self.by_id[key].info.requires)
            for item in self.hooks:
                if item.info.id in required:
                    await self._start(item)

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
            active = set()
            for owner in self.hooks:
                try:
                    available(data or {}, owner.info.id, self.catalog)
                except AuthFailure:
                    continue
                active.add(owner.info.id)
            for key in reversed(tuple(self.running)):
                if key not in active:
                    await self._stop(key)
            for owner in self.hooks:
                if owner.info.id in active:
                    await self._start(owner)

    async def watch(self) -> None:
        while True:
            await asyncio.sleep(5)
            try:
                await self.refresh()
            except Exception:
                logger.exception("Could not refresh plugin lifecycle")

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        if not self.hooks or self.context.runtime is None:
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
