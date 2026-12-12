"""Recover interrupted local publications under the same locks as an upload replay."""

import asyncio
import hashlib
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import Database
from app.modules.auth.avatar_models import UserAvatar
from app.modules.media.locking import lock_references
from app.modules.media.models import MediaAsset, MediaUploadReceipt
from app.modules.media.publishing import accept_staged
from app.modules.media.receive import lock_partial, staging_directory
from app.modules.media.storage import LocalObjectStorage
from app.modules.media.upload_workflow import Workflow, save

RETENTION = timedelta(hours=24)


def restore_original(storage: LocalObjectStorage, asset: MediaAsset) -> str:
    target = storage.path(asset.object_key)
    if target.exists():
        if target.stat().st_size == asset.size and storage.matches(asset.object_key, asset.sha256):
            return "complete"
        return "conflict"

    busy = False
    for path in staging_directory(storage.root).glob(f"{asset.id}.*.part"):
        try:
            if path.is_symlink():
                continue
            with path.open("r+b") as stream:
                try:
                    lock_partial(stream)
                except (BlockingIOError, PermissionError):
                    busy = True
                    continue
                if os.fstat(stream.fileno()).st_size != asset.size:
                    continue
                if hashlib.file_digest(stream, "sha256").hexdigest() != asset.sha256:
                    continue
                os.fsync(stream.fileno())
                target.parent.mkdir(parents=True, exist_ok=True)
                storage.link_original(path, target, asset.object_key, asset.sha256)
            path.unlink(missing_ok=True)
            return "complete"
        except FileNotFoundError:
            continue
    return "busy" if busy else "missing"


async def recover_staged(
    work: AsyncSession, settings: Settings, receipt: MediaUploadReceipt, asset: MediaAsset
) -> None:
    if asset.storage_id != "local":
        return
    now = datetime.now(UTC)
    storage = LocalObjectStorage(settings.uploads_directory)
    state = await asyncio.to_thread(restore_original, storage, asset)
    avatar = None
    if asset.purpose == "avatar":
        await lock_references(work)
        avatar = await work.get(UserAvatar, asset.id, with_for_update=True)
    removed = asset.purpose == "avatar" and (avatar is None or avatar.removed_at is not None)
    if state == "complete" and not removed:
        await accept_staged(work, settings, receipt, asset)
    elif not removed and (
        state == "busy" or (state == "missing" and asset.created_at + RETENTION > now)
    ):
        receipt.retry_at = now + timedelta(minutes=5)
    else:
        if state == "complete" and removed:
            await asyncio.to_thread(storage.remove, asset.object_key, asset.sha256)
        asset.status, asset.deleted_at = "failed", now
        if state != "conflict":
            asset.purged_at = asset.removed_at = now
        if avatar is not None:
            avatar.asset_id = asset.id
            avatar.removed_at = avatar.removed_at or now
        # Preserve the immutable receipt and reject attempts to reuse it with different input.
        save(
            receipt,
            Workflow(
                phase="failed", store_failed=True, message="上传中断或原文件无法校验，请重新上传"
            ),
        )


def old_parts(root: Path, before: float) -> list[tuple[Path, UUID | None]]:
    result = []
    for path in staging_directory(root).glob("*.part"):
        pieces = path.stem.split(".")
        try:
            ids = [UUID(piece) for piece in pieces]
            if len(ids) not in (1, 2) or [str(value) for value in ids] != pieces:
                continue
            if not path.is_symlink() and path.stat().st_mtime < before:
                result.append((path, ids[0] if len(ids) == 2 else None))
        except (ValueError, FileNotFoundError):
            continue
    return result


async def maintain_staging(settings: Settings) -> dict[str, int]:
    database = Database(settings.database.url.get_secret_value())
    now = datetime.now(UTC)
    try:
        async with database.session() as session:
            # Include legacy receipts which were committed without a recovery deadline.
            pending = select(MediaAsset.id).where(
                MediaAsset.status == "staging",
                MediaAsset.storage_id == "local",
                MediaAsset.created_at <= now - timedelta(minutes=5),
            )
            scheduled = await session.scalars(
                update(MediaUploadReceipt)
                .where(MediaUploadReceipt.id.in_(pending), MediaUploadReceipt.retry_at.is_(None))
                .values(retry_at=now)
                .returning(MediaUploadReceipt.id)
            )
            count = len(scheduled.all())
            await session.commit()
            expired = (now - RETENTION).timestamp()
            for path, owner in await asyncio.to_thread(
                old_parts, settings.uploads_directory, expired
            ):
                try:
                    with path.open("r+b") as stream:
                        try:
                            lock_partial(stream)
                        except (BlockingIOError, PermissionError):
                            continue
                        if os.fstat(stream.fileno()).st_mtime >= expired:
                            continue
                        if owner is not None:
                            status = await session.scalar(
                                select(MediaAsset.status).where(MediaAsset.id == owner)
                            )
                            if status == "staging":
                                continue
                    path.unlink(missing_ok=True)
                    count += 1
                except FileNotFoundError:
                    continue
            return {"processed": count}
    finally:
        await database.close()
