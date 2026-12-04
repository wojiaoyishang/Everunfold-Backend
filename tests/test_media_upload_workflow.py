"""The next plugin does not inherit an earlier step's cleanup status."""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import Base, Database
from app.core.plugins.registry import PluginRegistry
from app.core.process_logging import RuntimeLogFormatter
from app.modules.auth.models import User
from app.modules.media import upload_workflow
from app.modules.media.models import MediaAsset, MediaUploadReceipt
from app.modules.media.schemas import MediaUpload, MediaUploadStatus
from app.modules.media.service import MediaService
from app.plugin_sdk import MediaUploadStep, UploadStepResult, UploadStepStart
from tests.plugin_fixtures import collect_plugins, define_plugin


@pytest.mark.parametrize("policy", ["continue", "rollback"])
def test_reuse_receipt_tracks_only_opted_in_steps_and_preserves_published_asset(
    monkeypatch: pytest.MonkeyPatch,
    test_settings: Settings,
    policy: Literal["continue", "rollback"],
    caplog: pytest.LogCaptureFixture,
) -> None:
    start, reuse, cleanup = (
        AsyncMock(),
        AsyncMock(return_value=UploadStepStart(total=1)),
        AsyncMock(),
    )
    check = AsyncMock(return_value=UploadStepResult("failed", 0, 1, "private plugin error text"))
    monkeypatch.delenv("EVERUNFOLD_LOG_FORMAT", raising=False)
    steps = {
        "test.new": MediaUploadStep("new", "New uploads", start, check, cleanup, policy),
        "test.copy": MediaUploadStep(
            "copy", "Mirror", start, check, cleanup, policy, start_reused=reuse
        ),
    }
    monkeypatch.setattr(upload_workflow, "active_steps", AsyncMock(return_value=steps))
    event = AsyncMock()
    monkeypatch.setattr(upload_workflow, "stage_media_event", event)
    session = MagicMock(spec=AsyncSession)
    asset = MediaAsset(id=uuid4(), status="ready", revision=4)
    receipt = MediaUploadReceipt(id=uuid4(), asset_id=asset.id, reused=True)

    async def exercise() -> None:
        preview = await upload_workflow.registered_step_labels(session)
        assert [(step.id, step.label) for step in preview] == [
            ("test.new", "New uploads"),
            ("test.copy", "Mirror"),
        ]
        start.assert_not_awaited()
        reuse.assert_not_awaited()
        workflow = await upload_workflow.plan(session, test_settings, reused=True)
        assert [(step.id, step.status) for step in workflow.steps] == [
            ("test.new", "skipped"),
            ("test.copy", "pending"),
        ]
        await upload_workflow.advance(session, receipt, asset, test_settings, workflow)
        state, progress, _ = upload_workflow.upload_progress(asset, workflow)
        assert state == "processing" and [step.status for step in progress] == [
            "succeeded",
            "skipped",
            "running",
            "pending",
        ]
        assert receipt.retry_at is not None
        assert upload_workflow.upload_progress(asset, None)[0] == "ready"
        restored = upload_workflow.Workflow.model_validate(receipt.workflow)
        await upload_workflow.advance(session, receipt, asset, test_settings, restored)
        state, progress, _ = upload_workflow.upload_progress(asset, restored)
        assert state == ("failed" if policy == "rollback" else "ready")
        assert progress[-1].status == ("skipped" if policy == "rollback" else "succeeded")
        assert receipt.retry_at is None and asset.status == "ready" and asset.revision == 4
        assert asset.deleted_at is None
        start.assert_not_awaited()
        cleanup.assert_not_awaited()
        event.assert_not_awaited()
        reuse.assert_awaited_once()
        records = [r for r in caplog.records if hasattr(r, "media_upload_failure")]
        assert len(records) == 1
        line = RuntimeLogFormatter("celery").format(records[0])
        assert "private plugin error text" not in line
        failure = json.loads(line)
        assert failure["event"] == "media_upload_step_failed"
        assert failure["reason"] == "check_reported_failure"
        assert failure["step"] == "test.copy"
        assert failure["receipt_id"] == str(receipt.id)
        assert failure["level"] == ("error" if policy == "rollback" else "warning")

    asyncio.run(exercise())


def test_cleanup_retry_precedes_next_upload_step(
    monkeypatch: pytest.MonkeyPatch, test_settings: Settings
) -> None:
    optional = MediaUploadStep(
        id="compress",
        label="Compress",
        start=AsyncMock(return_value=UploadStepStart()),
        check=AsyncMock(return_value=UploadStepResult("failed", message="Compression failed")),
        cleanup=AsyncMock(side_effect=[OSError("cleanup unavailable"), None]),
        failure_policy="continue",
    )
    required = MediaUploadStep(
        id="mirror",
        label="Mirror",
        start=AsyncMock(return_value=UploadStepStart(total=1)),
        check=AsyncMock(return_value=UploadStepResult("succeeded", completed=1, total=1)),
        cleanup=AsyncMock(),
        failure_policy="rollback",
    )
    steps = {"test.compress": optional, "test.mirror": required}
    monkeypatch.setattr(
        upload_workflow,
        "active_steps",
        AsyncMock(return_value=steps),
    )
    enqueue = AsyncMock()
    monkeypatch.setattr(upload_workflow, "stage_media_event", enqueue)
    session = MagicMock(spec=AsyncSession)
    asset = MediaAsset(id=uuid4(), status="processing")
    receipt = MediaUploadReceipt(id=asset.id, asset_id=asset.id, reused=False)
    context = upload_workflow.Workflow()
    for key, step in steps.items():
        policy = step.failure_policy
        assert isinstance(policy, str)
        context.steps.append(
            upload_workflow.Step(
                id=key,
                label=step.label,
                status="pending",
                failure_policy=policy,
                timeout_seconds=step.timeout_seconds,
            )
        )

    async def advance() -> None:
        await upload_workflow.advance(session, receipt, asset, test_settings, context)

    async def exercise() -> None:
        await advance()
        await advance()
        assert context.steps[0].status == "failed"
        assert context.message == "正在清理失败的上传步骤"
        assert context.steps[1].status == "pending"
        _, projected, _ = upload_workflow.upload_progress(asset, context)
        assert [(step.id, step.status) for step in projected[1:-1]] == [
            (context.steps[0].id, "failed"),
            (context.steps[1].id, "pending"),
        ]
        assert asset.status == "processing" and receipt.retry_at is not None
        enqueue.assert_not_awaited()

        await advance()
        state, progress, message = upload_workflow.upload_progress(asset, context)
        assert state == "processing" and message == ""
        assert [step.status for step in progress] == ["succeeded", "warning", "running", "pending"]
        assert progress[1].message == "Compression failed"

        await advance()
        state, progress, message = upload_workflow.upload_progress(asset, context)
        assert state == "ready" and message == ""
        assert progress[-1].status == "succeeded" and receipt.retry_at is None
        enqueue.assert_awaited_once()

    asyncio.run(exercise())


def test_disabled_upload_step_waits_for_reactivation_before_cleanup(
    monkeypatch: pytest.MonkeyPatch, test_settings: Settings
) -> None:
    owner, build = "test.mirror", "a" * 64
    start = AsyncMock(return_value=UploadStepStart())
    check = AsyncMock()
    cleanup = AsyncMock()
    definition = MediaUploadStep("copy", "Copy", start, check, cleanup, "continue")

    def setup(registry: PluginRegistry) -> None:
        registry.media_uploads.register(definition)

    catalog = collect_plugins([(define_plugin(id=owner, title="Copy", setup=setup), build)])
    monkeypatch.setattr(upload_workflow, "plugin_catalog", lambda: catalog)
    monkeypatch.setattr(upload_workflow, "stage_media_event", AsyncMock())
    session = MagicMock(spec=AsyncSession)
    site = {
        "_backend_plugins": catalog.snapshot(),
        "extensions": {"enabled_plugins": [owner]},
    }
    session.scalar.return_value = site
    asset = MediaAsset(id=uuid4(), status="processing")
    receipt = MediaUploadReceipt(id=asset.id, asset_id=asset.id, reused=False)

    async def exercise() -> None:
        workflow = await upload_workflow.plan(session, test_settings)
        await upload_workflow.advance(session, receipt, asset, test_settings, workflow)
        start.assert_awaited_once()

        site["extensions"] = {"enabled_plugins": []}
        assert not (await upload_workflow.plan(session, test_settings)).steps
        await upload_workflow.advance(session, receipt, asset, test_settings, workflow)
        check.assert_not_awaited()
        cleanup.assert_not_awaited()
        assert asset.status == "processing" and receipt.retry_at is not None

        # The persisted receipt still owns its cleanup after the worker restarts.
        restored = upload_workflow.Workflow.model_validate(receipt.workflow)
        site["extensions"] = {"enabled_plugins": [owner]}
        await upload_workflow.advance(session, receipt, asset, test_settings, restored)
        cleanup.assert_awaited_once()
        check.assert_not_awaited()
        assert restored.steps[0].status == "warning" and asset.status == "ready"

    asyncio.run(exercise())


@pytest.mark.anyio
async def test_same_upload_retried_concurrently_has_one_receipt_and_asset(
    disposable_postgres: str, test_settings: Settings, tmp_path: Path
) -> None:
    from migrations import model_metadata  # noqa: F401

    db = Database(disposable_postgres)
    test_settings.media.uploads_path = str(tmp_path / "uploads")
    actor = uuid4()
    upload = MediaUpload(upload_id=str(uuid4()), filename="sample.bin")
    original = b"sample attachment"

    async def submit() -> MediaUploadStatus:
        async with db.session() as session:
            return await MediaService(session, test_settings).start_upload_media(
                upload, original, actor
            )

    try:
        async with db.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with db.session() as session, session.begin():
            session.add(
                User(
                    id=actor,
                    username="editor",
                    display_name="Editor",
                    role="admin",
                    password_hash="fixture",
                    created_at=datetime.now(UTC),
                )
            )

        first, replay = await asyncio.gather(submit(), submit())
        async with db.session() as session:
            receipt = await MediaService(session, test_settings).upload_status(
                upload.upload_id, actor
            )
            assert first == replay == receipt and receipt.status == "ready"
            assert await session.scalar(select(func.count()).select_from(MediaUploadReceipt)) == 1
            assert await session.scalar(select(func.count()).select_from(MediaAsset)) == 1
        assert [f.read_bytes() for f in tmp_path.rglob("original.*")] == [original]
    finally:
        await db.close()
