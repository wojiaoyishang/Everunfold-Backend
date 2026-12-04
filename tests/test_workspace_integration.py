"""Read reports from PostgreSQL while preserving ownership and audit capabilities."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.auth.models import User
from app.modules.auth.permissions import Actor
from app.modules.comments.workspace import workspace
from app.modules.comments.workspace_analytics import analytics
from app.modules.comments.workspace_models import ArticleViewDay
from app.modules.content.draft_models import ContentDraft, TranslationGroup
from app.modules.content.draft_repository import DraftRepository
from app.modules.content.draft_schemas import DraftQuery, DraftStatus
from app.modules.content.models import Content, SiteSettings
from app.modules.settings.models import FrontendNodeRegistry, SettingsDeliveryEvent
from app.modules.settings.node_registry import NodeBinding

pytestmark = pytest.mark.anyio


async def test_workspace_own_scope_and_no_audit_payloads(database_session: AsyncSession) -> None:
    id_ = uuid4()
    now = datetime.now(UTC)
    database_session.add(
        Content(
            id=id_,
            source="test",
            kind="article",
            title="Foreign private title",
            path="/test-workspace-" + str(id_),
            published_at=now,
            updated_at=now,
            author="Fixture",
            view_count=40,
        )
    )
    await database_session.flush()
    database_session.add(ArticleViewDay(content_id=id_, day=now.date(), views=4))
    await database_session.flush()
    actor = Actor(uuid4(), "test", "Test", "user", {"content:read": "own"})
    report = await analytics(database_session, actor, 7)
    assert report.total_views == 0 and report.period_views == 0
    assert report.all_time == [] and report.popular == []
    assert report.security is None and report.settings is None
    assert "Foreign private title" not in report.model_dump_json()
    viewer = Actor(uuid4(), "test", "Test", "user", {"content:read": "all"})
    allowed = await analytics(database_session, viewer, 7)
    assert any(row.id == id_ and row.views == 4 for row in allowed.popular)
    assert allowed.security is None and allowed.settings is None
    assert next(row.href for row in allowed.popular if row.id == id_) == "/test-workspace-" + str(
        id_
    )


async def test_content_queue_members_counts_and_authorized_links(
    database_session: AsyncSession, test_settings: Settings
) -> None:
    session = database_session
    owner = User(
        id=uuid4(),
        username=f"owner-{uuid4().hex}",
        display_name="Owner",
        password_hash="",
        role="user",
        active=True,
        created_at=datetime.now(UTC),
    )
    other = User(
        id=uuid4(),
        username=f"other-{uuid4().hex}",
        display_name="Other",
        password_hash="",
        role="user",
        active=True,
        created_at=datetime.now(UTC),
    )
    session.add_all([owner, other])
    await session.flush()
    # Sort these rows ahead of existing fixtures in a populated test database.
    now = datetime(2099, 1, 1, tzinfo=UTC)

    def draft(
        type_id: str, user: User, source: ContentDraft | None = None, language: str = "zh-CN"
    ) -> ContentDraft:
        identity = uuid4()
        group_id = source.translation_group_id if source else uuid4()
        if not source:
            session.add(TranslationGroup(id=group_id, type_id=type_id, source_id=identity))
        row = ContentDraft(
            id=identity,
            type_id=type_id,
            language=language,
            translation_group_id=group_id,
            created_by=user.id,
            title="Fixture",
            author=user.display_name,
            excerpt="",
            revision=1,
            created_at=now,
            updated_at=now,
            body=[],
        )
        session.add(row)
        return row

    original = draft("article", owner)
    original.revision, original.published_revision = 5, 3
    needs_review = draft("article", owner, original, "en")
    needs_review.translated_from_revision = 2
    reviewed = draft("article", owner, original, "fr")
    reviewed.translated_from_revision = 3
    shuo = draft("shuoshuo", owner)
    shuo.scheduled_for, shuo.scheduled_revision, shuo.scheduled_payload = now, 1, {}
    shuo.schedule_error = "invalid_schedule"
    mixed = draft("shuoshuo", owner)
    mixed.updated_at = datetime(2099, 2, 1, tzinfo=UTC)
    draft("shuoshuo", other, mixed, "en")
    trash = draft("article", owner, original, "de")
    trash.translated_from_revision, trash.deleted_at = 1, now
    await session.flush()

    reader = Actor(owner.id, owner.username, owner.display_name, "user", {"content:read": "own"})
    report = await workspace(session, reader, test_settings)
    assert all(item.href.endswith("/preview") for item in report.recent + report.upcoming)
    assert {item.id for item in report.recent} == {
        original.id,
        needs_review.id,
        reviewed.id,
        shuo.id,
    }
    assert [item.id for item in report.upcoming] == [shuo.id]
    assert report.failed_deliveries is None and report.failed_delivery_items == []
    repo = DraftRepository(session, owner_id=owner.id)
    expected: dict[DraftStatus, tuple[int | None, set[UUID]]] = {
        "draft": (report.drafts, {needs_review.id, reviewed.id, shuo.id}),
        "scheduled": (report.scheduled, {shuo.id}),
        "failed": (report.failed_schedules, {shuo.id}),
        "translations_to_review": (report.translations_to_review, {needs_review.id}),
    }
    for status, (count, ids) in expected.items():
        result = await repo.catalog(DraftQuery(type_id=None, status=status, grouped=False))
        assert result.total == count == len(ids)
        assert {item.id for item in result.items} == ids
    first_page = await repo.catalog(
        DraftQuery(type_id=None, status="draft", grouped=False, page_size=1)
    )
    assert first_page.total == 3 and len(first_page.items) == 1
    stale = await repo.catalog(
        DraftQuery(type_id="article", status="translations_to_review", grouped=True)
    )
    assert [item.id for item in stale.items] == [original.id]
    ungrouped = await repo.catalog(
        DraftQuery(type_id="article", status="translations_to_review", grouped=False)
    )
    roles = {member.id: member.needs_review for member in ungrouped.items[0].translations}
    assert roles[needs_review.id] and not roles[reviewed.id] and not roles[original.id]

    writer = Actor(
        owner.id,
        owner.username,
        owner.display_name,
        "user",
        {"content:read": "all", "content:write": "own"},
    )
    writer_report = await workspace(session, writer, test_settings)
    links = {item.id: item.href for item in writer_report.recent}
    assert links[mixed.id].endswith("/preview")
    assert links[shuo.id].endswith("/edit")


async def test_workspace_failed_delivery_queue_tracks_current_receiver_versions(
    database_session: AsyncSession, test_settings: Settings
) -> None:
    session = database_session
    site = await session.get(SiteSettings, 1)
    if site is None:
        site = SiteSettings(id=1, data={})
        session.add(site)
    site.source_epoch, site.generation, site.content_generation = uuid4(), 7, 11
    binding = NodeBinding(
        base_url="https://example.test",
        settings_receiver_url="https://example.test",
        nextjs_to_fastapi_token_env="QUEUE_INBOUND",
        fastapi_to_nextjs_token_env="QUEUE_OUTBOUND",
    )
    registry = await session.get(FrontendNodeRegistry, 1)
    if registry is None:
        registry = FrontendNodeRegistry(id=1, revision=1)
        session.add(registry)
    registry.nodes = {
        name: {"enabled": name == "queue-test"} for name in ("queue-test", "inactive")
    }
    registry.bindings = {name: binding.model_dump(mode="json") for name in registry.nodes}

    def delivery(node: str, resource: str, revision: int, *, applied: bool = False) -> None:
        session.add(
            SettingsDeliveryEvent(
                node_id=node,
                resource=resource,
                revision=revision,
                source_epoch=site.source_epoch,
                payload={},
                attempts=1,
                error="receiver_http_503",
                applied_at=datetime.now(UTC) if applied else None,
            )
        )

    delivery("queue-test", "public-settings", 7)
    delivery("queue-test", "public-content", 10)
    delivery("queue-test", "cache-policy", 1, applied=True)
    delivery("inactive", "public-content", 11)
    await session.flush()

    actor = Actor(uuid4(), "settings", "Settings", "user", {"settings:read": "all"})
    value = await workspace(session, actor, test_settings)
    assert value.failed_deliveries == len(value.failed_delivery_items) == 1
    assert value.failed_delivery_items[0].model_dump() == {
        "node_id": "queue-test",
        "resource": "public-settings",
        "revision": 7,
        "attempts": 1,
        "error": "receiver_http_503",
    }
    assert value.drafts is None and not value.recent
