"""Shared page and rendering capabilities require confirmed registrations across serving nodes."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import ColumnElement, func, or_, select, true, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.content.models import SiteSettings
from app.modules.pages.models import ManagedPage
from app.modules.pages.schemas import PageRegistration
from app.modules.settings.extensions_schemas import ExtensionInventory
from app.modules.settings.models import FrontendExtensionInventory, NodePolicy
from app.modules.settings.node_plugin_schemas import NodePluginPolicy
from app.modules.settings.node_registry import read_targets

if TYPE_CHECKING:
    from app.modules.settings.service import SettingsService

FRONTEND_HISTORY = "_frontend_plugin_history"
SHARED_FRONTEND = "_shared_frontend_plugins"
ACTIVATION_REVISIONS = "_frontend_plugin_activation_revisions"


def remember_contributions(
    data: dict[str, Any], node: str, inventories: list[ExtensionInventory]
) -> dict[str, Any]:
    """Retain identifiers for existing content when a node no longer reports a renderer."""
    history = data.get(FRONTEND_HISTORY, {})
    packages = dict(history.get(node, {}))
    for inventory in inventories:
        for plugin in inventory.plugins:
            old = packages.get(plugin.id, {})
            entry = {
                field: sorted(set(old.get(field, ())) | set(getattr(plugin, field)))
                for field in ("page_ids", "shortcodes", "components")
            }
            if any(entry.values()):
                packages[plugin.id] = entry
    if packages and packages != history.get(node):
        return {**data, FRONTEND_HISTORY: {**history, node: packages}}
    return data


@dataclass(frozen=True)
class ConfirmedContribution:
    build: str
    pages: dict[str, PageRegistration]
    shortcodes: frozenset[str]
    components: frozenset[str]


def confirmed_contributions(
    inventory: ExtensionInventory,
    policy: NodePluginPolicy,
    revision: int,
    epoch: UUID,
    activations: dict[str, int],
) -> dict[str, ConfirmedContribution]:
    report = inventory.management
    if (
        not report
        or report.source_epoch != epoch
        or sum(worker.count for worker in report.workers) != report.expected_workers
        or any(worker.error or worker.revision > revision for worker in report.workers)
    ):
        return {}
    pages = {page.id: page for page in inventory.pages.pages}
    return {
        plugin.id: ConfirmedContribution(
            plugin.build,
            {identity: pages[identity] for identity in plugin.page_ids},
            frozenset(plugin.shortcodes),
            frozenset(plugin.components),
        )
        for plugin in inventory.plugins
        if plugin.workspace is None
        and (plugin.page_ids or plugin.shortcodes or plugin.components)
        and plugin.id in policy.enabled
        and all(
            worker.revision >= activations.get(plugin.id, 1)
            and plugin.id in worker.enabled
            and worker.builds.get(plugin.id) == plugin.build
            for worker in report.workers
        )
    }


def common_contributions(
    nodes: list[dict[str, ConfirmedContribution]],
) -> dict[str, ConfirmedContribution]:
    return (
        {
            identity: contribution
            for identity, contribution in nodes[0].items()
            if all(node.get(identity) == contribution for node in nodes[1:])
        }
        if nodes
        else {}
    )


@dataclass(frozen=True)
class PageAvailability:
    known: frozenset[str]
    versions: dict[str, str]

    def allows(self, identity: str | None, version: object) -> bool:
        # Direct deployments of a legacy page manifest have no plugin owner.
        return (
            identity is None
            or identity not in self.known
            or (identity in self.versions and self.versions[identity] == version)
        )

    def allows_published(self, row: ManagedPage) -> bool:
        return self.allows(
            row.implementation_id, (row.published or {}).get("implementation_version")
        )

    def published_condition(self) -> ColumnElement[bool]:
        if not self.known:
            return true()
        version = func.coalesce(ManagedPage.published["implementation_version"].astext, "")
        return or_(
            ManagedPage.source != "registered",
            ManagedPage.type_id.not_in(self.known),
            tuple_(ManagedPage.type_id, version).in_(list(self.versions.items())),
        )

    async def unavailable_paths(self, session: AsyncSession) -> list[str]:
        if not self.known:
            return []
        path = ManagedPage.published["path"].astext
        return list(
            await session.scalars(
                select(path)
                .where(
                    ManagedPage.deleted_at.is_(None),
                    ManagedPage.published.is_not(None),
                    ManagedPage.published["enabled"].as_boolean().is_(True),
                    path.is_not(None),
                    ~self.published_condition(),
                )
                .distinct()
                .order_by(path)
            )
        )


def known_page_ids(data: dict[str, Any]) -> frozenset[str]:
    return frozenset(
        page
        for owners in data.get(FRONTEND_HISTORY, {}).values()
        for package in owners.values()
        for page in package.get("page_ids", ())
    )


async def page_availability(session: AsyncSession) -> PageAvailability:
    site = await session.get(SiteSettings, 1)
    data = site.data if site else {}
    return PageAvailability(known_page_ids(data), data.get(SHARED_FRONTEND, {}).get("pages", {}))


def record_plugin_activations(
    site: SiteSettings,
    node: str,
    before: NodePluginPolicy,
    after: NodePluginPolicy,
    revision: int,
) -> bool:
    old, enabled = set(before.enabled), set(after.enabled)
    if old == enabled:
        return False
    revisions = site.data.get(ACTIVATION_REVISIONS, {})
    active = {
        identity: minimum
        for identity, minimum in revisions.get(node, {}).items()
        if identity in enabled
    }
    active.update(dict.fromkeys(enabled - old, revision))
    site.data = {**site.data, ACTIVATION_REVISIONS: {**revisions, node: active}}
    return True


async def stage_shared_frontend_plugins(
    service: "SettingsService", site: SiteSettings, *, previous_known: frozenset[str] | None = None
) -> None:
    """Replicate only changing capability sets and their dependent page projection."""
    from app.modules.content.publication import ContentPublication

    session = service.session
    await session.flush()
    enabled = {
        node
        for node, target in (await read_targets(session, service.config)).items()
        if target.enabled
    }
    records = await session.execute(
        select(FrontendExtensionInventory, NodePolicy)
        .join(NodePolicy, NodePolicy.node_id == FrontendExtensionInventory.node_id)
        .where(FrontendExtensionInventory.node_id.in_(enabled))
    )
    activations = site.data.get(ACTIVATION_REVISIONS, {})
    confirmed = {
        inventory.node_id: confirmed_contributions(
            ExtensionInventory.model_validate(inventory.data),
            NodePluginPolicy.model_validate(policy.data["plugins"]),
            policy.revision,
            site.source_epoch,
            activations.get(inventory.node_id, {}),
        )
        for inventory, policy in records
        if policy.data.get("plugins") is not None
    }
    shared = common_contributions([confirmed.get(node, {}) for node in sorted(enabled)])
    builds = {identity: contribution.build for identity, contribution in shared.items()}
    pages = {
        identity: definition.version
        for contribution in shared.values()
        for identity, definition in contribution.pages.items()
    }
    previous = site.data.get(SHARED_FRONTEND, {})
    known = known_page_ids(site.data)
    pages_changed = (
        previous.get("pages", {}) != pages
        or (not previous and bool(known))
        or (previous_known is not None and previous_known != known)
    )
    if previous != {"builds": builds, "pages": pages}:
        site.data = {**site.data, SHARED_FRONTEND: {"builds": builds, "pages": pages}}
    if previous.get("builds") != builds:
        await service.publish_site_projection(site)
    if pages_changed:
        await ContentPublication(session, service.config).stage()
