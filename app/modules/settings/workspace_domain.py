"""The console and site administrator edit the same private, revisioned setting."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select

from app.modules.auth.models import AuthAuditEvent
from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings
from app.modules.settings.service import SettingsService
from app.modules.settings.workspace_domain_schemas import SaveWorkspaceDomain, WorkspaceDomainState

STORE_KEY = "_admin_workspace_domain"


def domain_state(saved: dict[str, Any] | None, deployment: str | None) -> WorkspaceDomainState:
    saved = saved or {}
    mode = saved.get("mode", "deployment")
    template = saved.get("template")
    return WorkspaceDomainState(
        mode=mode,
        template=template,
        revision=saved.get("revision", 0),
        deployment_template=deployment,
        effective_template=deployment if mode == "deployment" else template,
    )


async def read_workspace_domain(service: SettingsService) -> WorkspaceDomainState:
    row = (
        await service.session.execute(
            select(SiteSettings.data[STORE_KEY]).where(SiteSettings.id == 1)
        )
    ).one_or_none()
    if row is None:
        raise AuthFailure(503, 50320, "站点设置尚未初始化")
    return domain_state(row[0], service.config.admin_workspace_origin)


async def save_workspace_domain(
    service: SettingsService, change: SaveWorkspaceDomain, *, user_id: UUID | None
) -> WorkspaceDomainState:
    site = await service.site(locked=True)
    deployment = service.config.admin_workspace_origin
    previous = domain_state(site.data.get(STORE_KEY), deployment)
    if previous.revision != change.expected_revision:
        raise AuthFailure(409, 40920, "工作区域名已更改，请重新读取后再保存")
    if (previous.mode, previous.template) == (change.mode, change.template):
        return previous
    saved = {
        "mode": change.mode,
        "template": change.template,
        "revision": previous.revision + 1,
    }
    site.data = {**site.data, STORE_KEY: saved}
    service.session.add(
        AuthAuditEvent(
            user_id=user_id,
            action="workspace_domain_changed",
            created_at=datetime.now(UTC),
            details={
                "actor": "site_admin" if user_id else "deployment_console",
                "before": previous.model_dump(include=set(saved)),
                "after": saved,
            },
        )
    )
    await service.session.commit()
    return domain_state(saved, deployment)
