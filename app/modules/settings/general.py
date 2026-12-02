"""Compose the paired node's admin templates and save private extension fields."""

import logging
from collections.abc import Callable
from functools import partial
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Request

from app.core.plugins.general_settings import PRIVATE_KEY, GeneralSettings, binding_key
from app.core.plugins.loader import PluginCatalog, plugin_catalog
from app.core.plugins.state import plugin_availability
from app.core.responses import JSONResponseSuccess
from app.core.schemas import PublicResponse
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.settings.extensions_schemas import ExtensionInventory
from app.modules.settings.general_schemas import (
    GeneralCatalog,
    GeneralEdit,
    GeneralMeta,
    GeneralPage,
    GeneralSave,
    GeneralSource,
    GeneralValues,
    SettingId,
    Value,
)
from app.modules.settings.models import FrontendExtensionInventory, SettingsAudit
from app.modules.settings.node_plugin_schemas import NodeWorkspace
from app.modules.settings.node_plugins import read_workspace
from app.modules.settings.node_registry import NodeId
from app.modules.settings.router import PRIVATE_RULES, Access, Authorized
from app.modules.settings.service import SettingsService

router = APIRouter(prefix="/v1/admin/frontend-nodes/{node_id}/general-settings")
Side = Literal["backend", "frontend"]
log = logging.getLogger(__name__)


def apply_edits(settings: GeneralSettings, edits: list[GeneralEdit]) -> None:
    for edit in edits:
        page = settings.page(GeneralMeta(page_id=edit.page_id))
        if page is None:
            continue
        if edit.section:
            page.sections.add(edit.section)
        elif edit.component:
            page.components.add(edit.component)
        elif edit.target and edit.patch and page.components.get(edit.target):
            page.components.update(edit.target, edit.patch)


def compose(
    inventory: ExtensionInventory | None,
    workspace: NodeWorkspace,
    actor: Actor | None,
    backend: PluginCatalog,
    registered: dict[str, str],
    *,
    frontend_edits: bool = True,
) -> GeneralCatalog:
    pages: dict[str, GeneralPage] = {}
    sources: dict[str, list[GeneralSource]] = {}
    backend_page_owners: dict[str, str] = {}

    def bind(key: str, owner: str, side: Side, build: str, fields: list[str]) -> None:
        if not fields:
            return
        entries = sources.setdefault(key, [])
        existing = next((s for s in entries if s.owner == owner and s.side == side), None)
        if existing:
            existing.fields.extend(fields)
        else:
            entries.append(GeneralSource(owner=owner, side=side, build=build, fields=fields))

    def admit(page: GeneralPage) -> None:
        key = page.menu.meta.page_id
        if key not in pages and (
            actor is None or actor.role == "admin" or actor.allows(page.menu.permission)
        ):
            pages[key] = page.model_copy(deep=True)

    def contribute(
        owner: str, side: Side, build: str, callback: Callable[[GeneralSettings], None]
    ) -> None:
        # A broken optional package cannot partially mutate another package's page.
        proposal = [page.model_copy(deep=True) for page in pages.values()]
        settings = GeneralSettings(proposal, owner)
        try:
            callback(settings)
        except Exception:
            log.warning("Invalid general settings contribution from %s", owner)
            return
        for page in settings.snapshot():
            if actor and actor.role != "admin" and not actor.allows(page.menu.permission):
                continue
            key = page.menu.meta.page_id
            if side == "backend" and key not in pages:
                backend_page_owners[key] = owner
            pages[key] = page
            fields = [
                c.id
                for c in page.components
                if c.kind == "field" and c.id in settings.added_fields(key)
            ]
            bind(key, owner, side, build, fields)

    if inventory and inventory.general_settings and workspace.status != "disabled":
        for page in inventory.general_settings.pages:
            if page.menu.meta.page_id.startswith("core."):
                admit(page)
    packages = sorted(workspace.plugins, key=lambda p: p.id) if workspace.status == "ready" else []
    for package in packages:
        declaration = package.workspace
        if declaration and declaration.general_settings:
            for page in declaration.general_settings.pages:
                if any(
                    page.menu.meta.page_id == f"plugins.{package.id}.page.{p.id}"
                    and p.menu
                    and p.permission == page.menu.permission
                    for p in declaration.pages
                ):
                    key = page.menu.meta.page_id
                    if key in pages or any(
                        not c.id.startswith(package.id + ".") and not c.id.startswith("host.")
                        for c in page.components
                    ):
                        continue
                    admit(page)
                    if key in pages:
                        bind(
                            key,
                            package.id,
                            "frontend",
                            package.build,
                            [
                                c.id
                                for c in page.components
                                if c.kind == "field" and c.id.startswith(package.id + ".")
                            ],
                        )
    for item in backend.plugins:
        if workspace.status != "disabled" and registered.get(item.info.id) == item.info.build:
            for callback in item.general_settings:
                contribute(item.info.id, "backend", item.info.build, callback)
    if frontend_edits:
        for package in packages:
            if package.workspace and (manifest := package.workspace.general_settings):
                contribute(
                    package.id,
                    "frontend",
                    package.build,
                    partial(apply_edits, edits=manifest.edits),
                )
    for page in pages.values():
        page.sections.sort(key=lambda s: (s.order, s.id))
        page.components.sort(key=lambda c: (c.order, c.id))
    return GeneralCatalog(
        node_id=workspace.node_id,
        source_epoch=UUID(workspace.source_epoch),
        pages=list(pages.values()),
        sources=sources,
        backend_page_owners=backend_page_owners,
    )


async def catalog(ctx: Access, node: str) -> GeneralCatalog:
    if ctx.actor.auth_method != "session":
        raise AuthFailure(403, 40364, "请使用后台会话读取通用设置")
    return await paired_catalog(ctx.service, node, ctx.actor)


async def paired_catalog(
    service: SettingsService, node: str, actor: Actor | None
) -> GeneralCatalog:
    """A paired node may receive schema only, before applying its frontend edits."""
    workspace = await read_workspace(service, node, templates=True)
    row = await service.session.get(FrontendExtensionInventory, node)
    data = (await service.site()).data
    ready = plugin_availability(data, plugin_catalog()).ready
    return compose(
        ExtensionInventory.model_validate(row.data) if row else None,
        workspace,
        actor,
        PluginCatalog(tuple(ready.values())),
        {key: p.info.build for key, p in ready.items()},
        frontend_edits=actor is not None,
    )


@router.get("", response_model=PublicResponse[GeneralCatalog])
async def read_catalog(node_id: NodeId, request: Request, ctx: Authorized) -> JSONResponseSuccess:
    result = await catalog(ctx, node_id)
    parameters = request.headers.get("accept", "").lower().split(";")[1:]
    if not any(parameter.strip() == "page-owners=1" for parameter in parameters):
        result.backend_page_owners = None
    return JSONResponseSuccess(data=result, headers=PRIVATE_RULES)


@router.get("/{page_id}/{side}/{owner}", response_model=PublicResponse[GeneralValues])
async def read_values(
    node_id: NodeId, page_id: SettingId, side: Side, owner: SettingId, ctx: Authorized
) -> JSONResponseSuccess:
    return await source_values(ctx, node_id, page_id, side, owner, None)


@router.patch("/{page_id}/{side}/{owner}", response_model=PublicResponse[GeneralValues])
async def save_values(
    node_id: NodeId,
    page_id: SettingId,
    side: Side,
    owner: SettingId,
    ctx: Authorized,
    payload: GeneralSave,
) -> JSONResponseSuccess:
    return await source_values(ctx, node_id, page_id, side, owner, payload)


async def source_values(
    ctx: Access, node: str, page_id: str, side: Side, owner: str, payload: GeneralSave | None
) -> JSONResponseSuccess:
    if ctx.actor.role != "admin" or ctx.actor.auth_method != "session":
        raise AuthFailure(403, 40364, "请使用站点管理员会话管理扩展设置值")
    site = await ctx.service.site(locked=payload is not None)
    result = await catalog(ctx, node)
    source = next(
        (s for s in result.sources.get(page_id, []) if s.side == side and s.owner == owner), None
    )
    if source is None:
        raise AuthFailure(404, 40420, "此设置来源当前不可用")
    key = binding_key(side, node, owner, page_id)
    stored = site.data.get(PRIVATE_KEY, {})
    current = GeneralValues.model_validate(stored.get(key, {"revision": 1, "values": {}}))
    if payload is not None:
        if (
            payload.expected_revision != current.revision
            or payload.source_epoch != result.source_epoch
            or payload.expected_build != source.build
        ):
            raise AuthFailure(409, 40920, "设置或插件版本已更新")
        page = next(p for p in result.pages if p.menu.meta.page_id == page_id)
        fields = {c.id: c for c in page.components if c.id in source.fields}
        for name, value in payload.changes.items():
            field = fields.get(name)
            if (
                not field
                or type(value)
                is not {"string": str, "boolean": bool, "integer": int}.get(field.value_type or "")
                or (field.choices and value not in field.choices)
            ):
                raise AuthFailure(422, 42298, "设置项或值无效")
        if any(current.values.get(k) != v for k, v in payload.changes.items()):
            current = GeneralValues(
                revision=current.revision + 1, values={**current.values, **payload.changes}
            )
            site.data = {**site.data, PRIVATE_KEY: {**stored, key: current.model_dump(mode="json")}}
            ctx.service.session.add(
                SettingsAudit(
                    user_id=ctx.actor.id,
                    resource="general-settings",
                    revision=current.revision,
                    changes={
                        "node": node,
                        "page": page_id,
                        "side": side,
                        "owner": owner,
                        "keys": sorted(payload.changes),
                    },
                )
            )
            await ctx.service.session.commit()
    visible: dict[str, Value] = {k: v for k, v in current.values.items() if k in source.fields}
    return JSONResponseSuccess(
        data=GeneralValues(revision=current.revision, values=visible), headers=PRIVATE_RULES
    )
