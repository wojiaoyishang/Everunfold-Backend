"""Resolve media receivers from node membership, desired policy and worker reports."""

import hashlib
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.settings.extensions_schemas import ExtensionInventory
from app.modules.settings.media_mirror_schemas import (
    MIRROR_RECEIVER,
    MediaMirrorReceiverSettings,
    MirrorReadiness,
)
from app.modules.settings.models import FrontendExtensionInventory, NodePolicy
from app.modules.settings.node_plugin_schemas import NodePluginPolicy
from app.modules.settings.node_registry import NodeBinding, read_directory


@dataclass(frozen=True)
class Destination:
    origin: str
    token: str = field(repr=False)
    receive_directory: str = ""

    @property
    def scan_binding(self) -> str:
        # Preserve existing checkpoints on upgrade; changing only a public path needs no replay.
        if not self.receive_directory:
            return self.origin
        return (
            "storage:"
            + hashlib.sha256(f"{self.origin}\n{self.receive_directory}".encode()).hexdigest()
        )


@dataclass(frozen=True)
class Receiver:
    enabled: bool
    revision: int
    build: str | None
    readiness: MirrorReadiness
    destination: Destination | None = None
    settings: MediaMirrorReceiverSettings = field(default_factory=MediaMirrorReceiverSettings)
    paths_configurable: bool = False


def wants_media(policy: NodePluginPolicy) -> bool:
    return MIRROR_RECEIVER in policy.enabled and MIRROR_RECEIVER in policy.services


async def desired_nodes(session: AsyncSession, config: Settings) -> list[str]:
    # Stage committed changes even when a paired receiver is temporarily offline.
    paired = (await read_directory(session, config)).receivers
    policies = await session.scalars(select(NodePolicy).where(NodePolicy.node_id.in_(paired)))
    return [
        p.node_id
        for p in policies
        if wants_media(NodePluginPolicy.model_validate(p.data.get("plugins") or {}))
    ]


def receiver(
    config: Settings,
    node: str,
    epoch: UUID,
    active: bool,
    binding: NodeBinding | None,
    policy: NodePolicy | None,
    inventory: ExtensionInventory | None,
) -> Receiver:
    desired = NodePluginPolicy.model_validate(
        (policy.data.get("plugins") if policy else None) or {}
    )
    revision = policy.revision if policy else 0
    enabled = wants_media(desired)
    report = inventory.management if inventory else None
    package = (
        next((p for p in inventory.plugins if p.id == MIRROR_RECEIVER and p.server_entry), None)
        if inventory
        else None
    )
    build = package.build if package and report and report.source_epoch == epoch else None
    options = desired.options.get(MIRROR_RECEIVER, {})
    settings = MediaMirrorReceiverSettings.model_validate(
        {
            "receive_directory": options.get("receive_directory", ""),
            "public_prefix": (policy.data.get("media_mirror_public_prefix") if policy else None),
        }
    )
    fields = {f.key for f in package.management.fields} if package and package.management else set()
    paths_configurable = bool(build and {"public_prefix", "receive_directory"} <= fields)
    state: MirrorReadiness
    target = None
    if not active:
        state = "node_disabled"
    elif not binding or not binding.settings_receiver_url:
        state = "unpaired"
    elif len(token := binding.token(config, node, "outbound")) < 32:
        state = "credential_missing"
    elif not report or report.source_epoch != epoch or not policy:
        state = "awaiting_receiver"
    elif not build:
        state = "not_installed"
    elif MIRROR_RECEIVER not in report.server_allowed:
        state = "deployment_denied"
    elif not enabled:
        state = "disabled"
    elif settings.receive_directory and not paths_configurable:
        state = "receiver_upgrade_required"
    elif any(w.error == "reload_failed" for w in report.workers):
        state = "receiver_config_error"
    elif (
        sum(
            worker.count
            for worker in report.workers
            if not worker.error
            and worker.revision == revision
            and MIRROR_RECEIVER in worker.enabled
            and MIRROR_RECEIVER in worker.services
            and worker.builds.get(MIRROR_RECEIVER) == build
        )
        != report.expected_workers
    ):
        state = "awaiting_receiver"
    else:
        state = "ready"
        target = Destination(
            binding.settings_receiver_url.rstrip("/"), token, settings.receive_directory
        )
    return Receiver(
        enabled,
        revision,
        build,
        state,
        target,
        settings,
        paths_configurable,
    )


async def receivers(
    session: AsyncSession,
    config: Settings,
    epoch: UUID,
    only: str | None = None,
) -> dict[str, Receiver]:
    directory = await read_directory(session, config)
    nodes = [n for n in directory.entries if only is None or n == only]
    policies = {
        p.node_id: p
        for p in await session.scalars(select(NodePolicy).where(NodePolicy.node_id.in_(nodes)))
    }
    inventories = {
        i.node_id: ExtensionInventory.model_validate(i.data)
        for i in await session.scalars(
            select(FrontendExtensionInventory).where(FrontendExtensionInventory.node_id.in_(nodes))
        )
    }
    return {
        n: receiver(
            config,
            n,
            epoch,
            directory.entries[n].enabled,
            directory.bindings.get(n),
            policies.get(n),
            inventories.get(n),
        )
        for n in sorted(nodes)
    }
