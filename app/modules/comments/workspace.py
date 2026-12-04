"""Read-only, permission-filtered work queues; no synthetic dashboard counters."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from sqlalchemy.sql.elements import ColumnElement

from app.core.config import Settings
from app.modules.auth.permissions import Actor
from app.modules.comments.schemas import WorkspaceFailedDelivery, WorkspaceItem, WorkspaceSummary
from app.modules.comments.workspace_layout import read_layout
from app.modules.content.draft_models import ContentDraft
from app.modules.content.draft_repository import (
    draft_status_filter,
    draft_workspace_path,
    editable_draft,
    owned_draft,
)
from app.modules.content.models import Comment, SiteSettings
from app.modules.settings.models import SettingsDeliveryEvent
from app.modules.settings.node_registry import read_directory
from app.modules.settings.sync_status import current_deliveries, display_error


async def workspace(session: AsyncSession, actor: Actor, config: Settings) -> WorkspaceSummary:
    result = WorkspaceSummary(layout=await read_layout(session, actor))
    if actor.has("comments:read"):
        result.pending_comments = int(
            await session.scalar(
                select(func.count()).select_from(Comment).where(Comment.status == "pending")
            )
            or 0
        )
    if actor.has("content:read"):
        conditions: list[ColumnElement[bool]] = [ContentDraft.deleted_at.is_(None)]
        ownership = owned_draft(actor.id)
        if actor.permissions["content:read"] == "own":
            conditions.append(ownership)

        (
            result.drafts,
            result.scheduled,
            result.failed_schedules,
            result.translations_to_review,
        ) = (
            await session.execute(
                select(
                    func.count().filter(draft_status_filter("draft")),
                    func.count().filter(draft_status_filter("scheduled")),
                    func.count().filter(draft_status_filter("failed")),
                    func.count().filter(draft_status_filter("translations_to_review")),
                )
                .select_from(ContentDraft)
                .where(*conditions)
            )
        ).one()

        rows = (
            select(ContentDraft, editable_draft(actor))
            .options(
                load_only(
                    ContentDraft.id,
                    ContentDraft.type_id,
                    ContentDraft.title,
                    ContentDraft.updated_at,
                    ContentDraft.scheduled_for,
                    ContentDraft.schedule_error,
                )
            )
            .where(*conditions)
        )

        def item(row: ContentDraft, editable: bool) -> WorkspaceItem:
            return WorkspaceItem(
                id=row.id,
                title=row.title,
                href=draft_workspace_path(row.type_id, row.id, editable),
                updated_at=row.updated_at,
                scheduled_for=row.scheduled_for,
                error=row.schedule_error,
            )

        result.recent = [
            item(row, editable)
            for row, editable in await session.execute(
                rows.order_by(ContentDraft.updated_at.desc(), ContentDraft.id).limit(6)
            )
        ]
        result.upcoming = [
            item(row, editable)
            for row, editable in await session.execute(
                rows.where(draft_status_filter("scheduled"))
                .order_by(ContentDraft.scheduled_for, ContentDraft.id)
                .limit(6)
            )
        ]
    if actor.has("settings:read"):
        site = await session.get(SiteSettings, 1)
        if site is None:
            return result
        nodes = sorted((await read_directory(session, config)).receivers)
        event = SettingsDeliveryEvent
        failures = await session.execute(
            current_deliveries(site.source_epoch, site.generation, site.content_generation, nodes)
            .where(event.applied_at.is_(None), event.error != "")
            .order_by(event.node_id, event.resource)
            .with_only_columns(
                event.node_id, event.resource, event.revision, event.attempts, event.error
            )
        )
        result.failed_delivery_items = [
            WorkspaceFailedDelivery.model_validate(
                {**row._mapping, "error": display_error(row.error) or "delivery_failed"}
            )
            for row in failures
        ]
        result.failed_deliveries = len(result.failed_delivery_items)
    return result
