"""Keep the site's CDN configuration, public projection, and audit in one transaction."""

from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.media.locking import lock_references
from app.modules.settings.cdn_schemas import (
    MANAGED_KEY,
    STORE_KEY,
    CdnState,
    SaveCdnSettings,
    configured_cdn,
    frontend_cdn,
)
from app.modules.settings.extensions_schemas import ExtensionPreferences
from app.modules.settings.models import SettingsAudit
from app.modules.settings.service import SettingsService


def require_cdn_admin(actor: Actor) -> None:
    if actor.role != "admin" or actor.auth_method != "session":
        raise AuthFailure(403, 40364, "只有通过浏览器登录的站点管理员能管理 CDN")


async def save_cdn(service: SettingsService, actor: Actor, change: SaveCdnSettings) -> CdnState:
    require_cdn_admin(actor)
    session = service.session
    await lock_references(session)
    record = await service.site(locked=True)
    previous = configured_cdn(record.data)
    if previous.revision != change.expected_revision:
        raise AuthFailure(409, 40920, "CDN 配置已更改，请重新读取后再保存")
    if previous.settings == change.settings and record.data.get(MANAGED_KEY):
        return previous

    extensions = ExtensionPreferences.model_validate(record.data.get("extensions", {}))
    before = frontend_cdn(record.data, extensions)
    saved = CdnState(revision=previous.revision + 1, settings=change.settings)
    record.data = {**record.data, MANAGED_KEY: True, STORE_KEY: saved.model_dump(mode="json")}
    if frontend_cdn(record.data, extensions) != before:
        await service.publish_site_projection(record)
    session.add(
        SettingsAudit(
            user_id=actor.id,
            resource="cdn",
            revision=saved.revision,
            changes={
                "before": previous.settings.model_dump(),
                "after": saved.settings.model_dump(),
            },
        )
    )
    await session.commit()
    return saved
