"""First-party settings module, assembled only by the API process."""

from typing import Any


def router_init(ctx: object) -> dict[str, Any]:
    from fastapi import APIRouter

    from app.modules.settings.cache_router import router as cache_router
    from app.modules.settings.extensions_router import router as extensions_router
    from app.modules.settings.general import router as general_router
    from app.modules.settings.mail_router import router as mail_router
    from app.modules.settings.progress_router import router as progress_router
    from app.modules.settings.request_ip import router as request_ip_router
    from app.modules.settings.router import router as settings_router
    from app.modules.settings.runtime_router import router as runtime_router
    from app.modules.settings.translation_router import router as translation_router
    from app.modules.settings.workspace_sessions import router as workspace_router

    router = APIRouter()
    router.include_router(workspace_router)
    router.include_router(mail_router)
    router.include_router(progress_router)
    router.include_router(runtime_router)
    router.include_router(translation_router)
    router.include_router(settings_router)
    router.include_router(request_ip_router)
    router.include_router(cache_router)
    router.include_router(extensions_router)
    router.include_router(general_router)

    return {"id": "settings", "version": "0.1.0", "router": router}
