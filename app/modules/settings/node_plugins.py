"""Activation changes are scoped to a registered receiver and its verified build."""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import Request
from pydantic import ValidationError
from sqlalchemy import select

from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings
from app.modules.media.locking import lock_references
from app.modules.pages.availability import disabled_page_ids
from app.modules.settings.cdn_schemas import CdnFrontend, frontend_cdn
from app.modules.settings.extensions_schemas import (
    ExtensionInventory,
    ExtensionPreferences,
    FrontendPluginInfo,
)
from app.modules.settings.media_mirror_schemas import MIRROR_RECEIVER, MediaMirrorReceiverSettings
from app.modules.settings.models import FrontendExtensionInventory, NodePolicy
from app.modules.settings.node_plugin_schemas import (
    NodePluginChange,
    NodePluginPolicy,
    NodePresence,
    NodeWorkspace,
    Values,
    WorkspacePackage,
)
from app.modules.settings.node_registry import NodeBinding, read_targets
from app.modules.settings.schemas import PolicyState, SavePolicy
from app.modules.settings.service import SettingsService
from app.modules.settings.sync_access import recent_peer_ips


async def update_injection_projection(service: SettingsService, site: SiteSettings) -> None:
    await service.session.flush()
    targets = await read_targets(service.session, service.config)
    active = any(
        row.node_id in targets
        and targets[row.node_id].enabled
        and "core.page-injections" in (row.data.get("plugins") or {}).get("enabled", [])
        for row in await service.session.scalars(select(NodePolicy))
    )
    if active != bool(site.data.get("_node_page_injections")):
        site.data = {**site.data, "_node_page_injections": active}
        await service.publish_site_projection(site)


async def adopt_node(
    service: SettingsService,
    node: str,
    inventory: ExtensionInventory,
) -> None:
    if not inventory.management:
        return
    site = await service.site(locked=True)
    if inventory.management.source_epoch != site.source_epoch:
        raise AuthFailure(409, 40925, "节点来源已更改，请重新配对")
    current = await service.policy(node)
    if current.value.plugins is not None:
        return
    # An inventory, deployment allowlist, or shared settings write cannot grant activation.
    policy = NodePluginPolicy()
    if current.value.media_mirror_public_prefix is not None:
        policy.options["core.media-mirror"] = {
            "public_prefix": current.value.media_mirror_public_prefix
        }
    await service.stage_policy(
        node,
        SavePolicy(
            expected_revision=current.revision,
            value=current.value.model_copy(update={"plugins": policy}),
        ),
        None,
        plugin_change=True,
    )


def checked_options(plugin: FrontendPluginInfo, values: Values) -> Values:
    fields = {f.key: f for f in plugin.management.fields} if plugin.management else {}
    for key, value in values.items():
        field = fields.get(key)
        if field is None or (field.kind == "switch") != isinstance(value, bool):
            raise AuthFailure(422, 42298, "配置字段或类型与目标插件不符")
        if field.kind == "select" and value not in field.choices:
            raise AuthFailure(422, 42298, "配置选项无效")
        if field.kind == "color" and value and not re.fullmatch(r"#[a-fA-F0-9]{6}", str(value)):
            raise AuthFailure(422, 42298, "请选择有效的颜色")
        if field.kind == "url" and value:
            from app.modules.settings.urls import safe_url

            safe_url(str(value))
    if plugin.id == "core.cdn":
        cdn = CdnFrontend.model_validate(values)
        return {key: getattr(cdn, key) for key in values}
    return values


async def change_plugin(
    service: SettingsService, node: str, plugin_id: str, payload: NodePluginChange, actor: UUID
) -> PolicyState:
    await lock_references(service.session)
    site = await service.site(locked=True)
    current = await service.policy(node)
    if site.source_epoch != payload.source_epoch or current.revision != payload.expected_revision:
        raise AuthFailure(409, 40920, "节点或配置版本已更改，请刷新后再保存")
    if not current.delivery.enabled:
        raise AuthFailure(409, 40925, "请先启用节点并绑定接收器")
    row = await service.session.get(FrontendExtensionInventory, node)
    inventory = ExtensionInventory.model_validate(row.data) if row else None
    policy = current.value.plugins
    if not inventory or not inventory.management or not policy:
        raise AuthFailure(409, 40925, "请先升级前端并等待节点登记")
    plugin = next((p for p in inventory.plugins if p.id == plugin_id), None)
    if not plugin or plugin.build != payload.expected_build:
        raise AuthFailure(409, 40920, "目标插件的安装清单已更改，请刷新")
    enabled, services = set(policy.enabled), set(policy.services)
    if payload.enabled is not None:
        if payload.enabled:
            enabled.add(plugin_id)
            if plugin.server_entry:
                services.add(plugin_id)
        else:
            enabled.discard(plugin_id)
            services.discard(plugin_id)
    options = dict(policy.options)
    value = current.value.model_copy(deep=True)
    if payload.options is not None:
        try:
            visible = {
                f.key
                for f in (plugin.management.fields if plugin.management else [])
                if not f.requires_plugin or f.requires_plugin in enabled
            }
            if payload.options.keys() - visible:
                raise AuthFailure(422, 42298, "字段在目标节点不可用")
            checked = checked_options(plugin, payload.options)
        except ValueError as exc:
            raise AuthFailure(422, 42298, "插件配置值无效") from exc
        if plugin_id == MIRROR_RECEIVER:
            try:
                mirror = MediaMirrorReceiverSettings.model_validate(checked)
            except ValidationError as exc:
                raise AuthFailure(422, 42298, "接收目录或前端资源路径无效") from exc
            if "public_prefix" in visible:
                # Older receivers still read the top-level policy field.
                value.media_mirror_public_prefix = mirror.public_prefix
        retained = {k: v for k, v in options.get(plugin_id, {}).items() if k not in visible}
        options[plugin_id] = {**retained, **checked}
    value.plugins = NodePluginPolicy(
        enabled=sorted(enabled), services=sorted(services), options=options
    )
    if len(json.dumps(value.model_dump(mode="json"), ensure_ascii=False).encode()) > 55000:
        raise AuthFailure(413, 41320, "节点插件配置超过同步容量")
    visibility_changed = enabled != set(policy.enabled)
    page_ids = set(plugin.page_ids) if visibility_changed else set()
    disabled_before = page_ids & await disabled_page_ids(service.session) if page_ids else set()
    await service.stage_policy(
        node,
        SavePolicy(expected_revision=current.revision, value=value),
        actor,
        plugin_change=True,
    )
    if plugin_id == "core.page-injections" and visibility_changed:
        await update_injection_projection(service, site)
    if page_ids:
        await service.session.flush()
    if page_ids and (page_ids & await disabled_page_ids(service.session)) != disabled_before:
        from app.modules.content.publication import ContentPublication

        await ContentPublication(service.session, service.config).stage()
    await service.session.commit()
    return await service.policy(node)


async def read_workspace(
    service: SettingsService, node: str, *, templates: bool = False
) -> NodeWorkspace:
    directory = await read_targets(service.session, service.config)
    if node not in directory:
        raise AuthFailure(404, 40420, "节点不存在")
    site = await service.site()
    policy = await service.policy(node)
    state = policy.value.plugins
    row = await service.session.get(FrontendExtensionInventory, node)
    inventory = ExtensionInventory.model_validate(row.data) if row else None
    report = inventory.management if inventory else None
    packages: list[WorkspacePackage] = []
    status: Literal["ready", "pending", "unreported", "disabled"] = (
        "disabled" if not directory[node].enabled else "unreported" if row is None else "pending"
    )
    if (
        directory[node].enabled
        and state
        and report
        and report.source_epoch == site.source_epoch
        and inventory
    ):
        workers = [w for w in report.workers if not w.error and w.revision == policy.revision]
        if sum(w.count for w in workers) == report.expected_workers:
            status = "ready"
        confirmed = {
            p.id
            for p in inventory.plugins
            if status == "ready"
            and p.id in state.enabled
            and all(p.id in w.enabled and w.builds.get(p.id) == p.build for w in workers)
        }
        if confirmed != set(state.enabled):
            status = "pending"
        defaults = frontend_cdn(
            site.data, ExtensionPreferences.model_validate(site.data.get("extensions", {}))
        )
        for plugin in inventory.plugins:
            if plugin.id not in confirmed:
                continue
            options: Values = {}
            raw = state.options.get(plugin.id, {})
            for field in plugin.management.fields if plugin.management else []:
                if not field.public or (
                    field.requires_plugin and field.requires_plugin not in confirmed
                ):
                    continue
                if field.key in raw:
                    options[field.key] = raw[field.key]
                elif field.inherit_from and defaults:
                    options[field.key] = getattr(defaults, field.inherit_from.removeprefix("cdn."))

            declaration = plugin.workspace
            if declaration and not templates:
                declaration = declaration.model_copy(update={"general_settings": None})
            packages.append(
                WorkspacePackage(
                    id=plugin.id,
                    build=plugin.build,
                    workspace=declaration,
                    options=options,
                )
            )
    return NodeWorkspace(
        status=status,
        node_id=node,
        source_epoch=str(site.source_epoch),
        revision=policy.revision,
        reported_at=row.reported_at if row else None,
        plugins=packages,
    )


async def node_presence(
    service: SettingsService, request: Request, *, include_ip: bool = False
) -> list[NodePresence]:
    from app.modules.auth.router import auth_runtime
    from app.modules.settings.cache_router import ReceiverFailure, receiver_request
    from app.modules.settings.cache_schemas import CacheReceiverStatus, CacheReceiverTarget

    runtime = auth_runtime(request)
    site = await service.site()
    targets = await read_targets(service.session, service.config)
    reports = dict(
        (
            await service.session.execute(
                select(FrontendExtensionInventory.node_id, FrontendExtensionInventory.reported_at)
            )
        ).all()
    )
    epoch = str(site.source_epoch)
    # Probing slow receivers must not hold a database connection.
    await service.session.commit()
    peer_ips = await recent_peer_ips(runtime, list(targets)) if include_ip else {}
    limit = asyncio.Semaphore(6)

    async def check(node: str, target: NodeBinding) -> NodePresence:
        recent = reports.get(node)
        row = NodePresence(
            node_id=node,
            base_url=target.base_url,
            reported_at=recent,
            connection_ip=peer_ips.get(node),
            checked_at=datetime.now(UTC),
            state="unknown",
        )
        if not target.enabled:
            row.state = "disabled"
        elif not target.settings_receiver_url:
            row.state = "unconfigured"
        else:
            async with limit:
                try:
                    await receiver_request(
                        runtime,
                        target,
                        CacheReceiverTarget(node_id=node, source_epoch=epoch),
                        CacheReceiverStatus,
                    )
                    row.state = "online"
                except ReceiverFailure as exc:
                    if exc.state in {"rejected", "identity_mismatch", "credential_missing"}:
                        row.state = "rejected"
                    elif exc.state == "unreachable":
                        row.state = (
                            "stale"
                            if recent and recent > datetime.now(UTC) - timedelta(seconds=150)
                            else "offline"
                        )
                    else:
                        row.state = "stale" if recent else "unknown"
        return row

    return list(await asyncio.gather(*(check(node, target) for node, target in targets.items())))
