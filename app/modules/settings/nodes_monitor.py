"""Deployment-owned operations page, mounted only by the API entry point."""

from fastapi import FastAPI

from app.core.access_diagnostics import log_access
from app.core.config import Settings


def mount_nodes_monitor(application: FastAPI, settings: Settings | None) -> None:
    from .nodes_monitor_admin import router as admin_router

    application.include_router(admin_router)
    if settings is None:
        log_access("nodes_monitor", "configuration_unavailable")
        return
    if not settings.nodes_monitor.enabled:
        log_access(
            "nodes_monitor",
            "monitor_disabled",
            allowed_peer_ips=settings.internal_auth.allowed_peer_ips,
        )
        return
    from app.plugins.nodes_monitor.plugin import mount_console

    mount_console(application, settings)
