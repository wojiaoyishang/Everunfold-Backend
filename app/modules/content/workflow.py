"""Resolve a single authorized item to its immutable release and hook attempts."""

from datetime import UTC, datetime

from sqlalchemy import BigInteger, select

from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.content.cache_schemas import (
    ContentCacheNode,
    PublicationWorkflow,
    WorkflowQuery,
    WorkflowStep,
)
from app.modules.content.cache_service import _content_nodes
from app.modules.content.draft_models import ContentDraft
from app.modules.content.draft_repository import owned_draft
from app.modules.maintenance.glossary_models import GlossaryTerm
from app.modules.pages.models import ManagedPage
from app.modules.settings.models import CacheEventDelivery, CacheEventRecord
from app.modules.settings.service import SettingsService


async def publication_workflow(
    service: SettingsService, actor: Actor, payload: WorkflowQuery, *, retry: bool = False
) -> PublicationWorkflow:
    session = service.session
    can_retry = actor.allows("settings:write") and actor.auth_method == "session"
    if retry and (not can_retry or not payload.workflow_id or not payload.step):
        raise AuthFailure(403, 40364, "没有重试此任务的权限")
    if payload.kind == "page":
        allowed = (
            actor.allows("pages:read") and await session.get(ManagedPage, payload.id) is not None
        )
    elif payload.kind == "glossary":
        allowed = (
            actor.has("content:read") and await session.get(GlossaryTerm, payload.id) is not None
        )
    else:
        query = select(ContentDraft.id).where(
            ContentDraft.id == payload.id, ContentDraft.type_id == payload.kind
        )
        if not actor.allows("content:read"):
            query = query.where(owned_draft(actor.id))
        allowed = actor.has("content:read") and await session.scalar(query) is not None
    if not allowed:
        raise AuthFailure(404, 40454, "没有可查看的发布记录")
    site = await service.site()
    data = CacheEventRecord.data
    query_event = select(CacheEventRecord).where(
        data["content_id"].astext == str(payload.id),
        data["source_epoch"].astext == str(site.source_epoch),
        data["resource"].astext == "public-content",
    )
    if payload.workflow_id:
        query_event = query_event.where(CacheEventRecord.id == payload.workflow_id)
    event = await session.scalar(
        query_event.order_by(data["revision"].astext.cast(BigInteger).desc()).limit(1)
    )
    if not event:
        raise AuthFailure(404, 40454, "没有可查看的发布记录")
    revision = event.data["revision"]
    nodes: list[ContentCacheNode] = []
    admin = actor.has("settings:read")
    for n in await _content_nodes(service):
        if not n.enabled:
            continue
        row = n.sync["public-content"]
        done = (row.acknowledged or 0) >= revision
        nodes.append(
            ContentCacheNode(
                node_id=n.id if admin else str(len(nodes) + 1),
                state="applied" if done else row.state,
                acknowledged_revision=row.acknowledged,
                acknowledged_at=row.acknowledged_at,
                error=row.error if admin and not done else None,
            )
        )
    query_steps = (
        select(CacheEventDelivery)
        .where(CacheEventDelivery.event_id == event.id, CacheEventDelivery.progress.is_not(None))
        .order_by(CacheEventDelivery.plugin_id)
    )
    deliveries = list(
        await session.scalars(query_steps.with_for_update() if retry else query_steps)
    )
    if retry:
        target = next(
            (d for d in deliveries if d.plugin_id == payload.step and d.status == "failed"), None
        )
        if not target:
            raise AuthFailure(409, 40925, "此步骤当前无法重试")
        target.status = "pending"
        target.error = None
        target.attempts = 0
        target.available_at = datetime.now(UTC)
        target.progress = {
            k: v for k, v in (target.progress or {}).items() if k in {"phase", "title"}
        }
    steps = []
    for d in deliveries:
        p = d.progress or {}
        status = d.status
        if status == "pending":
            status = "running" if d.lease_id else "retrying" if d.attempts else "waiting"
        steps.append(
            WorkflowStep.model_validate(
                dict(
                    id=d.plugin_id,
                    title=p["title"],
                    status=status,
                    message=p.get("message", "") if admin else "",
                    completed=p.get("completed", 0),
                    total=p.get("total", 0),
                )
            )
        )
    result = PublicationWorkflow(
        workflow_id=event.id, revision=revision, nodes=nodes, steps=steps, can_retry=can_retry
    )
    if retry:
        await session.commit()
    return result
