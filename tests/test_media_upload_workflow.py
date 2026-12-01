"""The next plugin does not inherit an earlier step's cleanup status."""

import asyncio
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.media import upload_workflow
from app.modules.media.models import MediaAsset, MediaUploadReceipt
from app.plugin_sdk import MediaUploadStep, UploadStepResult, UploadStepStart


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
        "upload_steps",
        lambda: {key: ("test.plugin", "test-build", step) for key, step in steps.items()},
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
