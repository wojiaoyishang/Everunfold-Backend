"""Durable upload receipts and hash reuse, serialized across API processes."""

import asyncio
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.auth.avatar_models import UserAvatar
from app.modules.auth.models import AuthAuditEvent
from app.modules.auth.service import AuthFailure
from app.modules.media.locking import lock_references, media_operation
from app.modules.media.models import MediaAsset, MediaUploadReceipt
from app.modules.media.receive import ReceivedUpload
from app.modules.media.upload_workflow import advance, plan
from app.modules.settings.models import SettingsAudit

if TYPE_CHECKING:
    from app.modules.media.service import MediaService


async def bind_avatar(
    session: AsyncSession, actor: uuid.UUID, identity: uuid.UUID, asset: MediaAsset
) -> None:
    await lock_references(session)
    row = await session.get(UserAvatar, identity, with_for_update=True)
    if row is None or row.user_id != actor or row.removed_at is not None:
        raise AuthFailure(410, 41065, "头像已从个人图库移除，请重新上传")
    if row.asset_id is not None:
        return
    row.asset_id = asset.id
    session.add(
        AuthAuditEvent(
            user_id=actor,
            target_user_id=actor,
            action="avatar_uploaded",
            created_at=datetime.now(UTC),
            details={"avatar_id": str(row.id)},
        )
    )


async def publish(
    service: "MediaService",
    data: bytes | ReceivedUpload,
    mime: str,
    extension: str,
    filename: str,
    upload_id: str,
    actor: uuid.UUID,
    purpose: str,
    *,
    font_info: dict[str, Any] | None = None,
    source_id: uuid.UUID | None = None,
    recipe: dict[str, Any] | None = None,
    metadata: dict[str, str] | None = None,
) -> None:
    digest = data.digest if isinstance(data, ReceivedUpload) else hashlib.sha256(data).hexdigest()
    size = data.size if isinstance(data, ReceivedUpload) else len(data)
    identity = uuid.uuid5(actor, upload_id)
    name = filename.replace("\\", "/").split("/")[-1]
    if not name.strip() or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise AuthFailure(422, 42230, "文件名称无效")
    signature = hashlib.sha256(
        json.dumps([digest, name, purpose, str(source_id), recipe], sort_keys=True).encode()
    ).hexdigest()
    async with media_operation(
        service.session, f"media-request:{identity}", f"media-hash:{digest}"
    ) as work:
        if await work.scalar(
            select(MediaAsset.id)
            .where(MediaAsset.sha256 == digest, MediaAsset.purge_pending.is_(True))
            .limit(1)
        ):
            raise AuthFailure(409, 40939, "同一文件尚有未完成删除，请完成后重新上传")
        receipt = await work.get(MediaUploadReceipt, identity)
        if receipt:
            if receipt.signature != signature:
                raise AuthFailure(409, 40930, "该上传标识已经用于其他文件")
            asset = await work.get(MediaAsset, receipt.asset_id)
        else:
            reused = False
            # Compatibility with uploads made before receipts were introduced.
            asset = await work.get(MediaAsset, identity)
            if asset and (
                asset.sha256 != digest
                or asset.filename != name
                or asset.purpose != purpose
                or asset.source_id != source_id
                or asset.edit_recipe != recipe
            ):
                raise AuthFailure(409, 40930, "该上传标识已经用于其他文件")
            if asset is None and source_id is None:
                asset = await work.scalar(
                    select(MediaAsset)
                    .where(
                        MediaAsset.sha256 == digest,
                        MediaAsset.deleted_at.is_(None),
                        MediaAsset.status.in_(("ready", "processing")),
                    )
                    .order_by(
                        case((MediaAsset.status == "ready", 0), else_=1),
                        MediaAsset.created_at,
                        MediaAsset.id,
                    )
                    .limit(1)
                )
                reused = asset is not None
            if asset is None:
                if source_id:
                    await lock_references(work)
                    source = await work.get(MediaAsset, source_id)
                    if source is None or source.status != "ready" or source.deleted_at is not None:
                        raise AuthFailure(409, 40935, "原文件已不可用，请重新选择")
                now = datetime.now(UTC)
                asset = MediaAsset(
                    id=identity,
                    uploader_id=actor,
                    filename=name,
                    mime=mime,
                    size=size,
                    sha256=digest,
                    object_key=f"{now:%Y/%m}/{identity}/original.{extension}",
                    status="staging",
                    purpose=purpose,
                    storage_id="local",
                    source_id=source_id,
                    edit_recipe=recipe,
                    icon_enabled=purpose == "icon",
                    **(metadata or {}),
                )
                work.add(asset)
                await work.flush()
            receipt = MediaUploadReceipt(
                id=identity, signature=signature, asset_id=asset.id, reused=reused
            )
            if reused and asset.status == "ready":
                workflow = await plan(work, service.settings, reused=True)
                await advance(work, receipt, asset, service.settings, workflow)
            work.add(receipt)
        assert asset is not None
        if asset.status == "failed":
            # A replay observes the recorded rollback; it must not resurrect the original.
            return
        if asset.deleted_at is not None:
            raise AuthFailure(410, 41030, "这个上传对应的文件已经删除，请重新选择文件")
        if asset.status != "staging" and not await asyncio.to_thread(
            service.storage.path(asset.object_key).is_file
        ):
            raise AuthFailure(503, 50330, "原文件暂时不可用，请稍后重试")
        if font_info is not None and asset.font_info is None:
            asset.font_info = font_info
            asset.mime = mime
        promoted = purpose == "icon" and not asset.icon_enabled
        if promoted:
            asset.icon_enabled = True
            work.add(
                SettingsAudit(
                    user_id=actor,
                    resource=f"media:{asset.id}",
                    revision=asset.revision,
                    changes={"operation": "enable-icon"},
                )
            )
        if purpose == "avatar" and asset.status != "staging":
            await bind_avatar(work, actor, identity, asset)
        if asset.status == "staging":
            receipt.retry_at = datetime.now(UTC) + timedelta(minutes=5)
        # Keep the upload identity through process failure; write the bytes outside a transaction.
        await work.commit()
        if asset.status == "staging":
            await asyncio.to_thread(service.storage.publish, asset.object_key, data, digest)
            await accept_staged(work, service.settings, receipt, asset)
            await work.commit()


async def accept_staged(
    work: AsyncSession, settings: Settings, receipt: MediaUploadReceipt, asset: MediaAsset
) -> None:
    """The live publisher and recovery worker advance exactly the same durable workflow."""
    asset.status = "processing"
    if asset.purpose == "avatar":
        await bind_avatar(work, asset.uploader_id, receipt.id, asset)
    work.add(
        SettingsAudit(
            user_id=asset.uploader_id,
            resource=f"media:{asset.id}",
            revision=asset.revision,
            changes={
                "operation": "edit" if asset.source_id else "upload",
                "sha256": asset.sha256,
                "size": asset.size,
                "source_id": str(asset.source_id) if asset.source_id else None,
            },
        )
    )
    workflow = await plan(work, settings)
    await advance(work, receipt, asset, settings, workflow)
