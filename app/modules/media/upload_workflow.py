"""Resume stored uploads and compensate unfinished plugin steps outside the request."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid5

from pydantic import BaseModel, Field
from sqlalchemy import and_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.config import Settings
from app.core.database import Database
from app.core.plugins.loader import plugin_catalog
from app.core.plugins.media_events import stage_media_event
from app.core.plugins.media_uploads import MediaUploadStep
from app.core.plugins.state import plugin_availability
from app.modules.auth.avatar_models import UserAvatar
from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings
from app.modules.media.locking import media_operation
from app.modules.media.models import MediaAsset, MediaUploadReceipt
from app.modules.media.storage import LocalObjectStorage
from app.modules.media.upload_schemas import (
    UploadProgressStep,
    UploadState,
    UploadStepLabel,
    UploadStepState,
)
from app.modules.settings.models import SettingsAudit

logger = logging.getLogger(__name__)
RECHECK = timedelta(seconds=1)
CLEANUP_RETRY = timedelta(seconds=10)
LEGACY_WAIT_SECONDS = 25


class Step(UploadProgressStep):
    timeout_seconds: int
    deadline: datetime | None = None
    started: bool = False
    compensated: bool = False
    payload: dict[str, Any] = Field(default_factory=dict)


class Workflow(BaseModel):
    phase: Literal["processing", "rolling_back", "ready", "failed"] = "processing"
    steps: list[Step] = Field(default_factory=list)
    message: str = ""
    store_failed: bool = False


async def active_steps(session: AsyncSession) -> dict[str, MediaUploadStep]:
    catalog = plugin_catalog()
    data = await session.scalar(select(SiteSettings.data).where(SiteSettings.id == 1))
    steps = {
        f"{key}.{step.id}": step
        for key, plugin in plugin_availability(data or {}, catalog).ready.items()
        for step in plugin.media_upload_steps
    }
    return dict(sorted(steps.items(), key=lambda item: (item[1].order, item[0])))


async def registered_step_labels(session: AsyncSession) -> list[UploadStepLabel]:
    definitions = await active_steps(session)
    return [UploadStepLabel(id=key, label=step.label) for key, step in definitions.items()]


async def plan(session: AsyncSession, settings: Settings, *, reused: bool = False) -> Workflow:
    definitions = await active_steps(session)
    steps = []
    for key, definition in definitions.items():
        skip = reused and definition.start_reused is None
        step = Step(
            id=key,
            label=definition.label,
            status="skipped" if skip else "pending",
            timeout_seconds=definition.timeout_seconds,
        )
        if not skip:
            policy = definition.failure_policy
            step.failure_policy = policy(settings) if callable(policy) else policy
        steps.append(step)
    return Workflow(steps=steps)


def save(receipt: MediaUploadReceipt, workflow: Workflow, retry_at: datetime | None = None) -> None:
    receipt.workflow = workflow.model_dump(mode="json")
    receipt.retry_at = retry_at


def step_failure(receipt: MediaUploadReceipt, step: Step, reason: str, message: str) -> None:
    if step.status != "failed":
        logger.log(
            logging.ERROR if step.failure_policy == "rollback" else logging.WARNING,
            "Media upload step failed",
            extra={
                "media_upload_failure": {
                    "receipt_id": str(receipt.id),
                    "asset_id": str(receipt.asset_id),
                    "reused": receipt.reused,
                    "step": step.id,
                    "reason": reason,
                    "failure_policy": step.failure_policy,
                    "completed": step.completed,
                    "total": step.total,
                }
            },
        )
    step.status, step.message = "failed", message


async def cleanup_step(
    session: AsyncSession,
    asset: MediaAsset,
    settings: Settings,
    step: Step,
    definition: MediaUploadStep | None,
    *,
    rollback: bool,
) -> bool:
    if not step.started:
        return True
    if definition is None:
        logger.error("Missing upload cleanup handler for step %s", step.id)
        return False
    try:
        async with session.begin_nested():
            await definition.cleanup(session, asset, settings, step.payload, rollback)
        return True
    except Exception:
        logger.exception("Upload cleanup step failed: %s", step.id)
        return False


async def advance(
    session: AsyncSession,
    receipt: MediaUploadReceipt,
    asset: MediaAsset,
    settings: Settings,
    workflow: Workflow,
) -> None:
    if receipt.asset_id != asset.id:
        raise RuntimeError("Upload receipt does not belong to this asset")
    if receipt.reused:
        if asset.status != "ready" or asset.deleted_at is not None or asset.purge_pending:
            workflow.phase, workflow.message = "failed", "资源已不可用"
            save(receipt, workflow)
            return
    elif receipt.id != asset.id or asset.status != "processing":
        raise RuntimeError("Only the original unpublished asset may run the upload workflow")
    current = datetime.now(UTC)
    definitions = await active_steps(session) if workflow.steps else {}
    for index, step in enumerate(workflow.steps):
        if step.status in {"succeeded", "warning", "skipped"}:
            continue
        definition = definitions.get(step.id)
        if definition is None or (receipt.reused and definition.start_reused is None):
            step_failure(receipt, step, "step_unavailable", "上传步骤已不可用")
        elif step.status == "pending":
            step.started = True
            try:
                async with session.begin_nested():
                    start = definition.start_reused if receipt.reused else definition.start
                    assert start is not None
                    started = await start(session, asset, settings)
                    if started is not None:
                        update_step = Step.model_validate(
                            {
                                **step.model_dump(),
                                "status": "running",
                                "deadline": current + timedelta(seconds=step.timeout_seconds),
                                "payload": started.payload,
                                "failure_policy": started.failure_policy or step.failure_policy,
                                "total": started.total,
                                "completed": 0 if started.total is not None else None,
                                "message": started.message,
                            }
                        )
                        update_step.model_dump_json()
                if started is None:
                    step.status, step.started = "skipped", False
                    continue
                workflow.steps[index] = update_step
                # The delivery worker must be able to see start's committed intent.
                save(receipt, workflow, current + RECHECK)
                return
            except Exception:
                logger.exception("Could not start upload step: %s", step.id)
                step_failure(receipt, step, "start_failed", "上传步骤启动失败")
        elif step.status == "running":
            try:
                async with session.begin_nested():
                    result = await definition.check(session, asset, settings, step.payload)
                    if result.state not in {"pending", "succeeded", "failed"}:
                        raise ValueError("Invalid upload step result")
                    updated = UploadProgressStep.model_validate(
                        {
                            **step.model_dump(include=set(UploadProgressStep.model_fields)),
                            "completed": result.completed,
                            "total": result.total,
                            "message": result.message,
                        }
                    )
                step.completed, step.total, step.message = (
                    updated.completed,
                    updated.total,
                    updated.message,
                )
                if result.state == "succeeded":
                    step.status = "succeeded"
                    continue
                if result.state == "failed":
                    step_failure(
                        receipt, step, "check_reported_failure", result.message or "上传步骤失败"
                    )
                elif step.deadline is not None and current >= step.deadline:
                    step_failure(receipt, step, "step_timeout", "等待上传步骤超时")
                else:
                    save(receipt, workflow, current + RECHECK)
                    return
            except Exception:
                logger.exception("Could not check upload step: %s", step.id)
                if step.deadline is not None and current < step.deadline:
                    save(receipt, workflow, current + RECHECK)
                    return
                step_failure(receipt, step, "check_failed", "无法确认上传步骤的结果")
        if step.status == "failed":
            if receipt.reused:
                # The original and any in-flight delivery are shared with other requests.
                if step.failure_policy == "rollback":
                    workflow.phase, workflow.message = "failed", step.message or "上传步骤失败"
                    save(receipt, workflow)
                    return
                step.status = "warning"
                continue
            if step.failure_policy == "rollback":
                workflow.phase = "rolling_back"
                workflow.message = "正在撤销上传"
                asset.status, asset.deleted_at = "failed", current
                asset.revision += 1
                await session.execute(
                    update(UserAvatar)
                    .where(UserAvatar.asset_id == asset.id, UserAvatar.removed_at.is_(None))
                    .values(removed_at=current)
                )
                save(receipt, workflow, current)
                return
            if not await cleanup_step(session, asset, settings, step, definition, rollback=False):
                workflow.message = "正在清理失败的上传步骤"
                save(receipt, workflow, current + CLEANUP_RETRY)
                return
            step.status = "warning"
            workflow.message = ""

    workflow.phase = "ready"
    workflow.message = ""
    if not receipt.reused:
        asset.status = "ready"
        await stage_media_event(session, asset, "put", settings)
    save(receipt, workflow)


async def compensate(
    session: AsyncSession,
    receipt: MediaUploadReceipt,
    asset: MediaAsset,
    settings: Settings,
    workflow: Workflow,
) -> None:
    if receipt.id != asset.id or receipt.reused or asset.status != "failed":
        raise RuntimeError("Only the failed original asset may be compensated")
    current = datetime.now(UTC)
    definitions = await active_steps(session) if workflow.steps else {}
    for step in reversed(workflow.steps):
        if step.compensated or not step.started:
            continue
        if not await cleanup_step(
            session, asset, settings, step, definitions.get(step.id), rollback=True
        ):
            save(receipt, workflow, current + CLEANUP_RETRY)
            return
        step.compensated = True

    save(receipt, workflow, current + CLEANUP_RETRY)
    await session.commit()
    try:
        await asyncio.to_thread(
            LocalObjectStorage(settings.uploads_directory).remove, asset.object_key, asset.sha256
        )
    except OSError:
        logger.exception("Could not remove original for rolled-back upload: %s", receipt.id)
        return
    asset.purged_at = asset.removed_at = current
    workflow.phase = "failed"
    workflow.message = "上传已撤销，未生成资源链接"
    save(receipt, workflow)
    session.add(
        SettingsAudit(
            user_id=asset.uploader_id,
            resource=f"media:{asset.id}",
            revision=asset.revision,
            changes={"operation": "upload-rollback"},
        )
    )


async def reconcile_uploads(settings: Settings) -> dict[str, int]:
    database = Database(settings.database.url.get_secret_value())
    try:
        async with database.session() as session:
            due = (
                await session.execute(
                    select(MediaUploadReceipt.id, MediaAsset.sha256)
                    .join(MediaAsset, MediaAsset.id == MediaUploadReceipt.asset_id)
                    .where(MediaUploadReceipt.retry_at <= datetime.now(UTC))
                    .order_by(MediaUploadReceipt.retry_at, MediaUploadReceipt.id)
                    .limit(64)
                )
            ).all()
        for identity, digest in due:
            try:
                async with (
                    database.session() as session,
                    media_operation(
                        session, f"media-request:{identity}", f"media-hash:{digest}"
                    ) as work,
                ):
                    receipt = await work.get(MediaUploadReceipt, identity)
                    if (
                        receipt is None
                        or receipt.retry_at is None
                        or receipt.retry_at > datetime.now(UTC)
                    ):
                        continue
                    asset = await work.get(MediaAsset, receipt.asset_id)
                    assert asset is not None
                    if asset.status == "staging" and not receipt.reused and receipt.id == asset.id:
                        from app.modules.media.staging_recovery import recover_staged

                        await recover_staged(work, settings, receipt, asset)
                        await work.commit()
                        continue
                    if receipt.workflow is None:
                        continue
                    workflow = Workflow.model_validate(receipt.workflow)
                    if workflow.phase == "rolling_back":
                        await compensate(work, receipt, asset, settings, workflow)
                    elif workflow.phase == "processing":
                        await advance(work, receipt, asset, settings, workflow)
                    await work.commit()
            except Exception:
                logger.exception("Could not reconcile upload: %s", identity)
        return {"processed": len(due)}
    finally:
        await database.close()


async def read_upload(
    session: AsyncSession, actor: UUID, upload_id: str, *, accepted_only: bool = False
) -> tuple[MediaUploadReceipt, MediaAsset, Workflow | None]:
    owner = aliased(MediaUploadReceipt)
    result = (
        await session.execute(
            select(MediaUploadReceipt, MediaAsset, owner.workflow)
            .join(MediaAsset, MediaAsset.id == MediaUploadReceipt.asset_id)
            .outerjoin(owner, and_(MediaUploadReceipt.reused.is_(True), owner.id == MediaAsset.id))
            .where(MediaUploadReceipt.id == uuid5(actor, upload_id))
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if result is None:
        raise AuthFailure(404, 40432, "未找到该上传记录")
    receipt, asset, inherited = result
    if accepted_only and asset.status == "staging":
        # Storage was interrupted before acceptance. The caller can replay the same bytes/ID.
        raise AuthFailure(404, 40432, "未找到该上传记录")
    # Uploads deduplicated while a file was processing share its original workflow.
    snapshot = receipt.workflow if receipt.workflow is not None else inherited
    workflow = Workflow.model_validate(snapshot) if snapshot is not None else None
    return receipt, asset, workflow


def upload_progress(
    asset: MediaAsset, workflow: Workflow | None
) -> tuple[UploadState, list[UploadProgressStep], str]:
    waiting_for_rollback = workflow is not None and workflow.phase == "rolling_back"
    state: UploadState
    link_status: UploadStepState
    message = workflow.message if workflow else ""
    if workflow is not None and workflow.phase == "failed":
        state, link_status = "failed", "skipped"
    elif not waiting_for_rollback and (asset.deleted_at is not None or asset.purge_pending):
        state, link_status = "failed", "skipped"
        message = message or "资源已不可用"
    elif asset.status == "ready" and (workflow is None or workflow.phase == "ready"):
        state, link_status = "ready", "succeeded"
    else:
        state, link_status = "processing", "pending"
    store = UploadProgressStep(
        id="store",
        label="存入媒体库",
        status="failed"
        if workflow and workflow.store_failed
        else ("running" if asset.status == "staging" else "succeeded"),
    )
    steps = (
        [
            UploadProgressStep.model_validate(
                step.model_dump(include=set(UploadProgressStep.model_fields))
            )
            for step in workflow.steps
        ]
        if workflow
        else []
    )
    if state == "failed" or waiting_for_rollback:
        for public_step in steps:
            if public_step.status == "pending":
                public_step.status = "skipped"
    return (
        state,
        [store, *steps, UploadProgressStep(id="link", label="生成资源链接", status=link_status)],
        message,
    )


async def await_upload(
    session: AsyncSession, actor: UUID, upload_id: str
) -> tuple[MediaUploadReceipt, MediaAsset]:
    loop = asyncio.get_running_loop()
    end = loop.time() + LEGACY_WAIT_SECONDS
    while True:
        receipt, asset, workflow = await read_upload(session, actor, upload_id)
        state, _, message = upload_progress(asset, workflow)
        await session.commit()
        if state == "ready":
            return receipt, asset
        if state == "failed":
            raise AuthFailure(409, 40938, message or "上传失败")
        if loop.time() >= end:
            raise AuthFailure(503, 50331, "资源仍在处理，请使用相同上传标识查询或重试")
        await asyncio.sleep(RECHECK.total_seconds())
