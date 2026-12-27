"""Conservative checks across current references and retained history."""

import uuid

from sqlalchemy import Text, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.avatar_models import UserAvatar
from app.modules.auth.service import AuthFailure
from app.modules.content.collaboration.models import CollaborationDocument
from app.modules.content.draft_models import ContentDraft, DraftBranch, DraftMerge, DraftRevision
from app.modules.content.models import Comment, Content, SiteSettings
from app.modules.content.publication_models import ContentRelease
from app.modules.media.models import MediaAsset
from app.modules.pages.models import (
    ManagedPage,
    ManagedPageRevision,
    PageTemplate,
    PageTemplateRevision,
)
from app.modules.settings.models import SettingsAudit, SettingsDeliveryEvent
from app.modules.shortcodes.models import ShortcodeDefinition, ShortcodeVersion


async def require_unreferenced(
    session: AsyncSession,
    asset: MediaAsset,
    *,
    history: bool,
    removing_ids: set[uuid.UUID] | None = None,
) -> None:
    # IDs are stable through Base URL changes. Checking serialized documents also
    # finds IDs embedded in URLs/HTML/Markdown; false positives intentionally block removal.
    token = str(asset.id)
    from app.modules.maintenance.glossary_models import GlossaryTerm

    current = [
        select(ManagedPage.id).where(
            or_(
                cast(ManagedPage.data, Text).contains(token),
                cast(ManagedPage.published, Text).contains(token),
                cast(ManagedPage.applied_snapshot, Text).contains(token),
            )
        ),
        select(PageTemplate.id).where(
            or_(
                cast(PageTemplate.code, Text).contains(token),
                cast(PageTemplate.draft_value, Text).contains(token),
            )
        ),
        select(UserAvatar.id).where(
            UserAvatar.asset_id == asset.id, UserAvatar.removed_at.is_(None)
        ),
        select(DraftBranch.id).where(
            or_(
                cast(DraftBranch.base, Text).contains(token),
                cast(DraftBranch.fields, Text).contains(token),
            )
        ),
        select(DraftMerge.id).where(cast(DraftMerge.result, Text).contains(token)),
        select(ShortcodeDefinition.id).where(cast(ShortcodeDefinition.data, Text).contains(token)),
        select(CollaborationDocument.draft_id).where(
            cast(CollaborationDocument.media_ids, Text).contains(token)
        ),
        select(ContentDraft.id).where(
            or_(
                cast(ContentDraft.body, Text).contains(token),
                cast(ContentDraft.component_document, Text).contains(token),
                cast(ContentDraft.editor_settings, Text).contains(token),
                cast(ContentDraft.scheduled_payload, Text).contains(token),
            )
        ),
        select(SiteSettings.id).where(cast(SiteSettings.data, Text).contains(token)),
        select(Content.id).where(
            or_(
                cast(Content.content, Text).contains(token),
                cast(Content.component_document, Text).contains(token),
                cast(Content.media_urls, Text).contains(token),
                Content.cover_url.contains(token),
                cast(Content.editor_settings, Text).contains(token),
            )
        ),
        select(Comment.id).where(Comment.content.contains(token)),
        select(GlossaryTerm.id).where(
            or_(
                cast(GlossaryTerm.body, Text).contains(token),
                GlossaryTerm.feature_media_id.contains(token),
                cast(GlossaryTerm.seo, Text).contains(token),
            )
        ),
    ]
    for statement in current:
        if await session.scalar(statement.limit(1)) is not None:
            raise AuthFailure(409, 40936, "文件仍被站点设置或内容使用，请先移除引用")
    if history:
        retained = [
            select(ShortcodeVersion.id).where(cast(ShortcodeVersion.data, Text).contains(token)),
            select(DraftRevision.draft_id).where(
                cast(DraftRevision.snapshot, Text).contains(token)
            ),
            select(ManagedPageRevision.owner_id).where(
                cast(ManagedPageRevision.value, Text).contains(token)
            ),
            select(PageTemplateRevision.owner_id).where(
                cast(PageTemplateRevision.value, Text).contains(token)
            ),
            select(SettingsDeliveryEvent.id).where(
                cast(SettingsDeliveryEvent.payload, Text).contains(token),
            ),
            select(ContentRelease.revision).where(
                cast(ContentRelease.snapshot, Text).contains(token)
            ),
            select(SettingsAudit.id).where(
                SettingsAudit.resource == "public-settings",
                cast(SettingsAudit.changes, Text).contains(token),
            ),
            select(MediaAsset.id).where(
                MediaAsset.source_id == asset.id,
                MediaAsset.id.not_in(removing_ids or set()),
            ),
        ]
        for statement in retained:
            if await session.scalar(statement.limit(1)) is not None:
                raise AuthFailure(
                    409, 40937, "历史设置或编辑副本仍引用此原件，可以放入回收站，但暂不能删除原文件"
                )
