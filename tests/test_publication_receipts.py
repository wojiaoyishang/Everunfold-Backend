"""Per-item delivery is independent of other items in the same snapshot."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.core.config import FrontendConfig, Settings
from app.core.database import Base, Database
from app.modules.auth.avatar_models import UserAvatar
from app.modules.auth.business_auth import route_permission
from app.modules.auth.models import User
from app.modules.auth.permissions import Actor
from app.modules.content.cache_schemas import PublicationReceiptQuery
from app.modules.content.cache_service import publication_receipts
from app.modules.content.draft_models import ContentDraft, TranslationGroup
from app.modules.content.models import SiteSettings
from app.modules.content.publication_models import ContentRelease, receipt_index
from app.modules.media.models import MediaAsset
from app.modules.settings.models import (
    FrontendExtensionInventory,
    FrontendNodeRegistry,
    NodePolicy,
    SettingsAudit,
    SettingsDeliveryEvent,
)
from app.modules.settings.service import SettingsService


def test_receipts_are_read_only_and_bounded() -> None:
    assert route_permission("/v1/admin/content/publication/receipts", "POST", {}) == (
        "content:read",
        True,
    )
    assert route_permission("/v1/admin/content/cache", "POST", {}) == ("settings:write", False)
    with pytest.raises(ValidationError):
        PublicationReceiptQuery(ids=[uuid4() for _ in range(51)])


@pytest.mark.anyio
@pytest.mark.parametrize("index_from", [11, 12, 13], ids=["indexed", "mixed", "legacy"])
async def test_receipts_use_actual_item_ack_and_owner_scope(
    disposable_postgres: str, test_settings: Settings, index_from: int
) -> None:
    db = Database(disposable_postgres)
    tables = (
        SiteSettings,
        User,
        UserAvatar,
        MediaAsset,
        ContentDraft,
        TranslationGroup,
        ContentRelease,
        SettingsDeliveryEvent,
        FrontendExtensionInventory,
        FrontendNodeRegistry,
        NodePolicy,
        SettingsAudit,
    )
    node = FrontendConfig(
        enabled=True,
        settings_receiver_url="http://127.0.0.1:3000",
        nextjs_to_fastapi_token_env="TEST_NODE_A",
        fastapi_to_nextjs_token_env="TEST_NODE_B",
    )
    config = test_settings.model_copy(
        update={
            "frontends": {
                "main": node,
                "remote": node,
                "inactive": node.model_copy(update={"enabled": False}),
            }
        }
    )
    try:
        async with db.engine.begin() as connection:
            await connection.run_sync(
                Base.metadata.create_all,
                tables=[Base.metadata.tables[t.__tablename__] for t in tables],
            )
        async with db.session() as session:
            service = SettingsService(session, config)
            now = datetime.now(UTC)
            epoch, me, other = uuid4(), uuid4(), uuid4()
            owner = Actor(me, "me", "Me", "user", {"content:read": "own"})
            admin = Actor(
                other, "other", "Admin", "admin", {"content:read": "all", "settings:read": "all"}
            )
            session.add(SiteSettings(id=1, data={}, source_epoch=epoch, content_generation=12))
            session.add_all(
                User(
                    id=key,
                    username=str(key),
                    display_name="Test",
                    password_hash="test",
                    created_at=now,
                )
                for key in [me, other]
            )
            await session.flush()

            def draft(kind: str, author: UUID = me, group: UUID | None = None) -> UUID:
                key = uuid4()
                if not group:
                    session.add(TranslationGroup(id=key, source_id=key, type_id=kind))
                session.add(
                    ContentDraft(
                        id=key,
                        translation_group_id=group or key,
                        type_id=kind,
                        language="en" if group else "zh-CN",
                        title="title",
                        excerpt="",
                        author="author",
                        created_by=author,
                        body=[],
                        revision=4,
                        published_revision=3,
                        created_at=now,
                        updated_at=now,
                    )
                )
                return key

            article = draft("article")
            note = draft("shuoshuo")
            discussed = draft("article")
            foreign = draft("article", other)
            mixed = draft("article")
            draft("article", other, mixed)
            for rev in [11, 12]:
                snapshot = {
                    "contents": [
                        {"id": str(article), "text": str(rev)},
                        {"id": str(note), "text": "same"},
                        {"id": str(discussed), "text": "same"},
                    ],
                    "comments": {str(discussed): [{"text": str(rev)}]},
                }
                session.add(
                    ContentRelease(
                        source_epoch=epoch,
                        revision=rev,
                        snapshot=snapshot,
                        receipt_index=receipt_index(snapshot) if rev >= index_from else None,
                    )
                )
                for name in ["main", "remote"]:
                    session.add(
                        SettingsDeliveryEvent(
                            node_id=name,
                            source_epoch=epoch,
                            resource="public-content",
                            revision=rev,
                            payload={},
                            applied_at=None if rev == 12 and name == "remote" else now,
                        )
                    )
            await session.flush()
            result = await publication_receipts(
                service, owner, [article, note, foreign, mixed, discussed]
            )
            rows = {item.id: item for item in result.items}
            assert set(rows) == {article, note, discussed}
            assert rows[discussed].applied == 1
            assert rows[article].published_revision == 3
            assert (rows[article].applied, rows[article].pending, rows[article].total) == (1, 1, 2)
            assert rows[note].applied == 2
            assert (await publication_receipts(service, owner, [article])).items[0].nodes is None
            details = (await publication_receipts(service, admin, [article])).items[0].nodes
            assert details and {n.node_id: n.state for n in details} == {
                "main": "applied",
                "remote": "pending",
            }
            session.add(
                SettingsAudit(
                    user_id=other,
                    resource=f"content-cache:shuoshuo:{note}",
                    revision=12,
                    changes={"source_epoch": str(epoch)},
                )
            )
            await session.flush()
            assert (await publication_receipts(service, owner, [note])).items[0].applied == 1
    finally:
        await db.close()
