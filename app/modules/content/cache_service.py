"""Maintain a content projection while keeping complete replica releases immutable."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Text, cast, column, func, select, true
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.content.cache_schemas import (
    ContentCacheCommand,
    ContentCacheNode,
    ContentCacheState,
    ContentCacheStatus,
    ContentCacheTarget,
    PublicationReceipt,
    PublicationReceipts,
)
from app.modules.content.draft_models import ContentDraft
from app.modules.content.draft_repository import owned_draft
from app.modules.content.models import SiteSettings
from app.modules.content.publication import ContentPublication
from app.modules.content.publication_models import ContentRelease
from app.modules.media.locking import lock_references
from app.modules.pages.models import ManagedPage
from app.modules.settings.cache_event_schema import CacheChange
from app.modules.settings.models import SettingsAudit
from app.modules.settings.node_registry import read_directory
from app.modules.settings.nodes_schemas import NodeStatus, ReceiverProbe
from app.modules.settings.service import SettingsService
from app.modules.settings.sync_status import read_history

type Projection = tuple[dict[str, Any] | None, list[dict[str, Any]] | None]


async def _content_nodes(service: SettingsService) -> list[NodeStatus]:
    directory = await read_directory(service.session, service.config)
    targets = directory.targets
    nodes = [
        NodeStatus(
            id=node,
            enabled=entry.enabled,
            base_url=entry.base_url,
            receiver_configured=bool(
                (binding := targets.get(node)) and binding.settings_receiver_url
            ),
            receiver=ReceiverProbe(state="unavailable"),
        )
        for node, entry in directory.entries.items()
    ]
    await read_history(
        service.session, nodes, datetime.now(UTC), service.config.outbox.max_attempts
    )
    return nodes


def _node_receipt(
    node: NodeStatus,
    *,
    published: bool,
    previously_published: bool,
    matches: bool,
    manual_floor: int | None,
) -> ContentCacheNode:
    row = node.sync["public-content"]
    state: ContentCacheStatus = row.state
    if state not in {"disabled", "not_configured"}:
        if not published and not previously_published and not manual_floor:
            state = "not_published"
        elif matches and (not manual_floor or (row.acknowledged or 0) >= manual_floor):
            state = "applied"
        elif state == "applied":
            state = "unqueued"
    return ContentCacheNode(
        node_id=node.id,
        state=state,
        acknowledged_revision=row.acknowledged,
        acknowledged_at=row.acknowledged_at,
        error=row.error if state in {"retrying", "failed"} else None,
    )


async def _receipt_matches(
    session: AsyncSession, site: SiteSettings, revisions: set[int], identities: set[str]
) -> dict[tuple[str, int], bool | None]:
    """Use complete item fingerprints only when all compared releases have them."""
    indexes = (
        await session.execute(
            select(ContentRelease.revision, ContentRelease.receipt_index).where(
                ContentRelease.source_epoch == site.source_epoch,
                ContentRelease.revision.in_(revisions),
            )
        )
    ).all()
    indexed = {rev: index for rev, index in indexes if index is not None}
    if len(indexed) == len(indexes):
        head = indexed.get(site.content_generation, {})
        return {
            (key, rev): index[key] == head.get(key)
            for rev, index in indexed.items()
            for key in identities
            if key in index
        }

    # A pre-upgrade node acknowledgement can refer to an unindexed historical release.
    # Expand each relevant snapshot once. Only comparisons, never article bodies, leave SQL.
    snapshot = ContentRelease.snapshot
    entries = func.jsonb_array_elements(snapshot["contents"]).table_valued(column("value", JSONB))
    identity = entries.c.value["id"].astext
    versions = (
        select(
            ContentRelease.revision,
            identity.label("identity"),
            entries.c.value.label("body"),
            snapshot["comments"][identity].label("comments"),
        )
        .select_from(ContentRelease)
        .join(entries, true())
        .where(
            ContentRelease.source_epoch == site.source_epoch,
            ContentRelease.revision.in_(revisions),
            identity.in_(identities),
        )
        .cte("versions")
    )
    wanted = versions.alias("wanted")
    return {
        (key, revision): same
        for key, revision, same in (
            await session.execute(
                select(
                    versions.c.identity,
                    versions.c.revision,
                    (versions.c.body == wanted.c.body)
                    & versions.c.comments.is_not_distinct_from(wanted.c.comments),
                )
                .select_from(versions)
                .outerjoin(
                    wanted,
                    (wanted.c.identity == versions.c.identity)
                    & (wanted.c.revision == site.content_generation),
                )
            )
        ).all()
    }


async def publication_receipts(
    service: SettingsService, actor: Actor, ids: list[UUID]
) -> PublicationReceipts:
    """One page of authorized drafts. Compare the published items, not global counters."""
    scope = actor.permissions.get("content:read")
    if scope not in {"all", "own"}:
        raise AuthFailure(403, 40364, "没有执行此操作的权限")
    session = service.session
    # A publish updates the draft and stages its snapshot in one transaction.
    site = await session.scalar(
        select(SiteSettings).where(SiteSettings.id == 1).with_for_update(read=True)
    )
    if site is None:
        raise AuthFailure(503, 50320, "站点设置尚未初始化")
    query = select(ContentDraft.id, ContentDraft.type_id, ContentDraft.published_revision).where(
        ContentDraft.id.in_(ids),
        ContentDraft.deleted_at.is_(None),
        ContentDraft.type_id.in_(("article", "shuoshuo")),
        ContentDraft.published_revision.is_not(None),
    )
    if scope == "own":
        query = query.where(owned_draft(actor.id))
    drafts = (await session.execute(query)).all()
    if not drafts:
        return PublicationReceipts(items=[])

    nodes = [node for node in await _content_nodes(service) if node.enabled]
    revisions = {site.content_generation} | {
        row.acknowledged
        for node in nodes
        if (row := node.sync["public-content"]).acknowledged is not None
    }
    resources = {key: f"content-cache:{kind}:{key}" for key, kind, _ in drafts}
    floors = dict(
        (
            await session.execute(
                select(SettingsAudit.resource, func.max(SettingsAudit.revision))
                .where(
                    SettingsAudit.resource.in_(resources.values()),
                    SettingsAudit.changes["source_epoch"].astext == str(site.source_epoch),
                )
                .group_by(SettingsAudit.resource)
            )
        ).all()
    )

    matches = await _receipt_matches(session, site, revisions, {str(key) for key in resources})
    results = []
    for key, _, published_revision in drafts:
        assert published_revision is not None
        published = (str(key), site.content_generation) in matches
        states = []
        for node in nodes:
            acknowledged = node.sync["public-content"].acknowledged
            previous = (str(key), acknowledged) if acknowledged is not None else None
            states.append(
                _node_receipt(
                    node,
                    published=published,
                    previously_published=previous in matches,
                    matches=bool(previous and matches.get(previous)),
                    manual_floor=floors.get(resources[key]),
                )
            )
        results.append(
            PublicationReceipt(
                id=key,
                published_revision=published_revision,
                published=published,
                total=len(states),
                applied=sum(s.state == "applied" for s in states),
                pending=sum(s.state in {"pending", "retrying"} for s in states),
                failed=sum(s.state == "failed" for s in states),
                not_configured=sum(s.state == "not_configured" for s in states),
                nodes=states if actor.has("settings:read") and len(ids) == 1 else None,
            )
        )
    return PublicationReceipts(items=results)


class ContentCache:
    def __init__(self, service: SettingsService, target: ContentCacheTarget) -> None:
        self.service, self.target = service, target
        self.session = service.session
        self.audit_resource = f"content-cache:{target.kind}:{target.id}"

    async def _ensure_content(self) -> None:
        if self.target.kind == "page":
            statement = select(ManagedPage.id).where(ManagedPage.id == self.target.id)
        else:
            statement = select(ContentDraft.id).where(
                ContentDraft.id == self.target.id, ContentDraft.type_id == self.target.kind
            )
        if await self.session.scalar(statement) is None:
            raise AuthFailure(404, 40454, "内容不存在")

    async def _projections(self, site: SiteSettings, revisions: set[int]) -> dict[int, Projection]:
        snapshot = ContentRelease.snapshot
        identity = str(self.target.id)
        item = func.jsonb_path_query_first(
            snapshot["pages" if self.target.kind == "page" else "contents"],
            cast("$[*] ? (@.id == $id)", JSONPATH),
            func.jsonb_build_object("id", cast(identity, Text)),
            type_=JSONB,
        )
        rows = await self.session.execute(
            select(ContentRelease.revision, item, snapshot["comments"][identity]).where(
                ContentRelease.source_epoch == site.source_epoch,
                ContentRelease.revision.in_(revisions),
            )
        )
        return {revision: (entry, comments) for revision, entry, comments in rows}

    async def _inspect(self, site: SiteSettings) -> tuple[ContentCacheState, tuple[str, ...]]:
        nodes = await _content_nodes(self.service)
        history = [node.sync["public-content"] for node in nodes]
        revisions = {site.content_generation} | {
            row.acknowledged for row in history if row.acknowledged is not None
        }
        projections = await self._projections(site, revisions)
        wanted = projections.get(site.content_generation, (None, None))
        manual_floor = await self.session.scalar(
            select(func.max(SettingsAudit.revision)).where(
                SettingsAudit.resource == self.audit_resource,
                SettingsAudit.changes["source_epoch"].astext == str(site.source_epoch),
            )
        )
        paths = {wanted[0]["path"]} if wanted[0] is not None else set()
        states: list[ContentCacheNode] = []
        for node, row in zip(nodes, history, strict=True):
            actual = projections.get(row.acknowledged) if row.acknowledged is not None else None
            if actual and actual[0] is not None:
                paths.add(actual[0]["path"])
            states.append(
                _node_receipt(
                    node,
                    published=wanted[0] is not None,
                    previously_published=actual is not None and actual[0] is not None,
                    matches=actual == wanted,
                    manual_floor=manual_floor,
                )
            )
        return (
            ContentCacheState(
                published=wanted[0] is not None,
                manageable=bool(paths),
                nodes=states,
            ),
            tuple(sorted(paths)),
        )

    async def state(self) -> ContentCacheState:
        await self._ensure_content()
        # Both reads of the site generation and the receipt comparison use the same head.
        site = await self.session.scalar(
            select(SiteSettings).where(SiteSettings.id == 1).with_for_update(read=True)
        )
        if site is None:
            raise AuthFailure(503, 50320, "站点设置尚未初始化")
        return (await self._inspect(site))[0]

    async def run(self, command: ContentCacheCommand, actor_id: UUID) -> ContentCacheState:
        await lock_references(self.session)
        await self._ensure_content()
        site = await self.service.site(locked=True)
        state, paths = await self._inspect(site)
        if not state.manageable:
            raise AuthFailure(409, 40925, "此内容暂无可维护的公开副本")
        publication = ContentPublication(self.session, self.service.config)
        if command.action == "clear":
            await publication.stage(CacheChange("projection_changed", self.target.id, paths))
        else:
            # A retry uses the published projection and existing durable delivery protocol.
            await publication.stage_retry(None)
        self.session.add(
            SettingsAudit(
                user_id=actor_id,
                resource=self.audit_resource,
                revision=site.content_generation,
                changes={"action": command.action, "source_epoch": str(site.source_epoch)},
            )
        )
        await self.session.commit()
        return await self.state()
