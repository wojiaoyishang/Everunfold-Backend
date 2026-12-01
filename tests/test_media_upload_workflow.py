"""The next plugin does not inherit an earlier step's cleanup status."""

import asyncio
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.plugins.loader import collect_plugins
from app.core.plugins.registry import PluginRegistry
from app.modules.media import upload_workflow
from app.modules.media.models import MediaAsset, MediaUploadReceipt
from app.plugin_sdk import MediaUploadStep, UploadStepResult, UploadStepStart, define_plugin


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
