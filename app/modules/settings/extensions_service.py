"""Extension activation is data; executable packages remain deployment-owned."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import false, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import FrontendConfig, Settings
from app.core.plugins.loader import plugin_catalog
from app.core.plugins.state import enabled_ids, installed_info
from app.modules.auth.models import AuthAuditEvent
from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings
from app.modules.media.locking import lock_references
from app.modules.pages.availability import disabled_page_ids, remember_contributions
from app.modules.pages.registration import install_manifest
from app.modules.settings.extensions_schemas import (
    ExtensionCatalog,
    ExtensionInventory,
    ExtensionPreferences,
    NodeExtensionInventory,
)
from app.modules.settings.models import (
    FrontendExtensionInventory,
    NodePolicy,
    SettingsDeliveryEvent,
)
from app.modules.settings.node_plugins import adopt_node
from app.modules.settings.node_registry import read_targets, registry_record
from app.modules.settings.service import SettingsService


def catalog_inventory(data: dict[str, Any]) -> ExtensionInventory:
    # The legacy extension catalog has strict consumers. Templates use their own endpoint.
    inventory = ExtensionInventory.model_validate(data)
    inventory.general_settings = None
    if inventory.management:
        for worker in inventory.management.workers:
            worker.route_counts = None
    for plugin in inventory.plugins:
        if plugin.workspace:
            plugin.workspace.general_settings = None
    return inventory


async def catalog(session: AsyncSession, config: Settings) -> ExtensionCatalog:
    records = {
        row.node_id: row for row in await session.scalars(select(FrontendExtensionInventory))
    }
    site = await session.get(SiteSettings, 1)
    data = site.data if site else {}
    plugins = plugin_catalog()
    infos = {item.id: item for item in installed_info(data)}
    for item in plugins.plugins:
        infos.setdefault(item.info.id, item.info)
    policies = {r.node_id: r for r in await session.scalars(select(NodePolicy))}
    failures = dict(
        (
            await session.execute(
                select(SettingsDeliveryEvent.node_id, SettingsDeliveryEvent.error)
                .join(
                    NodePolicy,
                    (NodePolicy.node_id == SettingsDeliveryEvent.node_id)
                    & (NodePolicy.revision == SettingsDeliveryEvent.revision),
                )
                .where(
                    SettingsDeliveryEvent.resource == "cache-policy",
                    SettingsDeliveryEvent.source_epoch == site.source_epoch if site else false(),
                    SettingsDeliveryEvent.applied_at.is_(None),
                )
            )
        ).all()
    )
    return ExtensionCatalog(
        backend_plugins=[
            item.model_copy(update={"preview": config.BACKEND_BASE_URL.rstrip("/") + item.preview})
            if config.BACKEND_BASE_URL and item.preview.startswith("/plugin-assets/")
            else item
            for item in infos.values()
        ],
        backend_enabled=sorted(enabled_ids(data)),
        site_revision=site.generation if site else 0,
        backend_in_sync=not plugins.invalid_packages
        and {item.id: item.build for item in installed_info(data)}
        == {item.info.id: item.info.build for item in plugins.plugins},
        nodes=[
            NodeExtensionInventory(
                node_id=node,
                enabled=target.enabled,
                base_url=target.base_url,
                source_epoch=str(site.source_epoch) if site else "",
                policy=policies[node].data.get("plugins") if node in policies else None,
                revision=policies[node].revision if node in policies else 1,
                delivery_error=failures.get(node),
                reported_at=records[node].reported_at if node in records else None,
                inventory=catalog_inventory(records[node].data) if node in records else None,
            )
            for node, target in (await read_targets(session, config)).items()
        ],
    )


async def install_inventory(
    session: AsyncSession,
    config: Settings,
    node: str,
    value: ExtensionInventory,
    *,
    authorized_target: FrontendConfig | None = None,
    public_url: str | None = None,
) -> None:
    await lock_references(session)
    site = await SettingsService(session, config).site(locked=True)
    target = (await read_targets(session, config)).get(node)
    if authorized_target is not None and (target != authorized_target or not target.enabled):
        raise AuthFailure(403, 40320, "内部请求未通过验证")
    if target is None:
        raise AuthFailure(404, 40420, "节点不存在")
    from app.modules.settings.backend_plugins import validate_names

    validate_names(site.data, value)
    record = await session.get(FrontendExtensionInventory, node)
    # Worker receipts and presence heartbeats do not change registered page types.
    pages_changed = record is None or record.data.get("pages") != value.pages.model_dump(
        mode="json"
    )
    disabled_before = await disabled_page_ids(session) if pages_changed else set()
    if record is None or record.data.get("plugins") != [
        p.model_dump(mode="json") for p in value.plugins
    ]:
        inventories = [ExtensionInventory.model_validate(record.data), value] if record else [value]
        site.data = remember_contributions(site.data, node, inventories)
    if pages_changed:
        await install_manifest(session, config, node, value.pages, commit=False)
    await adopt_node(SettingsService(session, config), node, value)
    encoded = value.model_dump(mode="json")
    if record is None:
        session.add(
            FrontendExtensionInventory(node_id=node, data=encoded, reported_at=datetime.now(UTC))
        )
    else:
        if record.data != encoded:
            record.data = encoded
        record.reported_at = datetime.now(UTC)
    if pages_changed:
        await session.flush()
        if disabled_before != await disabled_page_ids(session):
            from app.modules.content.publication import ContentPublication

            await ContentPublication(session, config).stage()
    if public_url is not None and authorized_target is not None:
        registry = await registry_record(session, lock=True)
        if registry is not None and target.base_url != public_url:
            registry.nodes = registry.nodes | {
                node: {**registry.nodes[node], "base_url": public_url}
            }
            registry.revision += 1
            session.add(
                AuthAuditEvent(
                    action="frontend_node_public_url",
                    created_at=datetime.now(UTC),
                    details={
                        "node_id": node,
                        "before": target.base_url,
                        "after": public_url,
                        "revision": registry.revision,
                        "actor": "authenticated_frontend",
                    },
                )
            )
    await session.commit()


async def validate_activation(
    session: AsyncSession,
    config: Settings,
    value: ExtensionPreferences,
    before: ExtensionPreferences,
) -> None:
    if (value.enabled_plugins is None) != (before.enabled_plugins is None):
        raise AuthFailure(422, 42298, "请刷新设置后再修改插件")
    inventories = await catalog(session, config)
    enabled = [node for node in inventories.nodes if node.enabled]
    backend_ids = {item.id for item in inventories.backend_plugins}
    for plugin in inventories.backend_plugins:
        if value.enables(plugin.id) and any(
            not value.enables(dependency) for dependency in plugin.requires
        ):
            raise AuthFailure(422, 42298, "请同时启用依赖插件，或先停用依赖它的插件")
    if value.theme and value.theme != before.theme:
        definitions = [
            next((theme for theme in node.inventory.themes if theme.id == value.theme), None)
            if node.inventory
            else None
            for node in enabled
        ]
        if (
            not definitions
            or any(theme is None for theme in definitions)
            or len({theme.model_dump_json() for theme in definitions if theme is not None}) != 1
        ):
            raise AuthFailure(422, 42298, "主题尚未在所有启用节点部署，请先完成部署登记")
    for plugin_id in sorted(value.changed_plugins(before)):
        if not value.enables(plugin_id):
            continue
        if plugin_id in backend_ids:
            if not inventories.backend_in_sync:
                raise AuthFailure(422, 42298, "后端插件尚未完成部署登记，请先同步插件目录")
            continue
        plugin_definitions = [
            next((plugin for plugin in node.inventory.plugins if plugin.id == plugin_id), None)
            if node.inventory
            else None
            for node in enabled
        ]
        if (
            not plugin_definitions
            or any(plugin is None for plugin in plugin_definitions)
            or len({plugin.build for plugin in plugin_definitions if plugin is not None}) != 1
        ):
            raise AuthFailure(422, 42298, "插件尚未在所有启用节点部署，请先完成部署登记")
