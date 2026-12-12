"""Owned avatar reservations bound quota races; immutable originals use the shared publisher."""

import asyncio
import hashlib
import io
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID, uuid5

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import Select, func, select

from app.core.config import Settings
from app.modules.auth.avatar_models import AvatarPolicy, UserAvatar
from app.modules.auth.avatar_schemas import (
    AvatarCatalog,
    AvatarItem,
    AvatarPolicySave,
    AvatarPolicyState,
    AvatarUpload,
    AvatarUploadStatus,
)
from app.modules.auth.models import AuthAuditEvent, User
from app.modules.auth.operations import AccountOperations
from app.modules.auth.service import AuthFailure
from app.modules.media.locking import lock_references, media_operation
from app.modules.media.models import MediaAsset, MediaUploadReceipt
from app.modules.media.publishing import publish
from app.modules.media.receive import ReceivedUpload
from app.modules.media.service import MediaService
from app.modules.media.upload_workflow import (
    await_upload,
    read_upload,
    registered_step_labels,
    upload_progress,
)

if TYPE_CHECKING:
    from app.modules.auth.accounts_service import AccountsService


def avatar_signature(filename: str, data: bytes | ReceivedUpload) -> str:
    digest = hashlib.sha256(filename.encode() + b"\0")
    if isinstance(data, ReceivedUpload):
        with data.path.open("rb") as stream:
            hashlib.file_digest(stream, lambda: digest)
    else:
        digest.update(data)
    return digest.hexdigest()


def normalize_avatar(data: bytes | ReceivedUpload, edge: int) -> bytes:
    try:
        with Image.open(
            data.path if isinstance(data, ReceivedUpload) else io.BytesIO(data)
        ) as source:
            if source.format not in {"JPEG", "PNG", "WEBP"} or getattr(source, "n_frames", 1) != 1:
                raise ValueError("unsupported avatar format")
            if source.width * source.height > 16000000:
                raise ValueError("avatar dimensions too large")
            image = ImageOps.exif_transpose(source).convert("RGBA")
            image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            image.info.clear()
            output = io.BytesIO()
            image.save(output, format="WEBP", quality=90, method=4)
            return output.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as error:
        raise AuthFailure(
            422, 42265, "请选择静态 JPG、PNG 或 WebP 图片，像素总量不超过1600万"
        ) from error


def policy_state(row: AvatarPolicy) -> AvatarPolicyState:
    return AvatarPolicyState.model_validate(row, from_attributes=True)


def avatar_records(owner_id: UUID) -> Select[UserAvatar, MediaAsset, str]:
    return (
        select(UserAvatar, MediaAsset, MediaUploadReceipt.workflow["phase"].as_string())
        .outerjoin(MediaAsset, MediaAsset.id == UserAvatar.asset_id)
        .outerjoin(MediaUploadReceipt, MediaUploadReceipt.id == UserAvatar.id)
        .where(UserAvatar.user_id == owner_id, UserAvatar.removed_at.is_(None))
    )


def avatar_item(
    row: UserAvatar, asset: MediaAsset | None, phase: str | None = None, *, reused: bool = False
) -> AvatarItem:
    available = (
        asset is not None
        and row.asset_id == asset.id
        and asset.status == "ready"
        and asset.deleted_at is None
        and not asset.purge_pending
        and phase in {None, "ready"}
    )
    pending = (
        phase in {"processing", "rolling_back"}
        or row.asset_id is None
        or (asset is not None and asset.status in {"staging", "processing"})
    )
    return AvatarItem(
        id=row.id,
        filename=row.filename,
        created_at=row.created_at,
        status="ready" if available else "pending" if pending else "unavailable",
        url="/media/" + asset.object_key if available and asset else None,
        reused=reused,
    )


class AvatarService:
    def __init__(self, accounts: "AccountsService", config: Settings) -> None:
        self.accounts, self.config, self.session = accounts, config, accounts.session

    async def policy(self) -> AvatarPolicyState:
        row = await self.session.get(AvatarPolicy, 1)
        if row is None:
            raise AuthFailure(503, 50365, "头像上传设置尚未就绪")
        return policy_state(row)

    async def save_policy(self, actor: User, payload: AvatarPolicySave) -> AvatarPolicyState:
        cached = await self.accounts.operations.read(
            payload.operation_id, actor.id, "avatar_policy", payload
        )
        if cached is not None:
            return AvatarPolicyState.model_validate(cached)
        row = await self.session.get(AvatarPolicy, 1, with_for_update=True)
        assert row is not None
        if row.revision != payload.expected_revision:
            raise AuthFailure(409, 40965, "头像上传限制已被修改，请重新读取")
        for name, value in payload.value.model_dump().items():
            setattr(row, name, value)
        row.revision += 1
        self.accounts.audit(
            actor, "avatar_policy_updated", actor, policy=payload.value.model_dump()
        )
        result = policy_state(row)
        await self.accounts.operations.remember(
            payload.operation_id,
            actor.id,
            "avatar_policy",
            payload,
            result.model_dump(mode="json"),
            sensitive=True,
        )
        await self.session.commit()
        return result

    async def catalog(self, actor: User) -> AvatarCatalog:
        now = datetime.now(UTC)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        records = await self.session.execute(
            avatar_records(actor.id).order_by(UserAvatar.created_at.desc(), UserAvatar.id)
        )
        rows = [avatar_item(row, asset, phase) for row, asset, phase in records]
        today = await self.session.scalar(
            select(func.count())
            .select_from(UserAvatar)
            .where(UserAvatar.user_id == actor.id, UserAvatar.created_at >= start)
        )
        return AvatarCatalog(
            items=rows,
            policy=await self.policy(),
            plugin_steps=await registered_step_labels(self.session),
            uploaded_today=today or 0,
            retained=len(rows),
            resets_at=start + timedelta(days=1),
        )

    async def upload(
        self, actor: User, metadata: AvatarUpload, data: bytes | ReceivedUpload
    ) -> AvatarItem:
        repeated = await self._store_upload(actor, metadata, data)
        receipt, asset = await await_upload(self.session, actor.id, str(metadata.upload_id))
        row = await self.get_upload_row(actor, metadata.upload_id)
        if row.removed_at is not None:
            raise AuthFailure(410, 41065, "头像已从个人图库移除，请重新上传")
        return avatar_item(row, asset, reused=repeated or receipt.reused)

    async def start_upload(
        self, actor: User, metadata: AvatarUpload, data: bytes | ReceivedUpload
    ) -> AvatarUploadStatus:
        repeated = await self._store_upload(actor, metadata, data)
        status = await self.upload_status(actor, metadata.upload_id)
        if repeated and status.item is not None:
            status.item.reused = True
        return status

    async def get_upload_row(self, actor: User, upload_id: UUID) -> UserAvatar:
        row = await self.session.get(
            UserAvatar, uuid5(actor.id, str(upload_id)), populate_existing=True
        )
        if row is None or row.user_id != actor.id:
            raise AuthFailure(404, 40432, "未找到该上传记录")
        return row

    async def upload_status(self, actor: User, upload_id: UUID) -> AvatarUploadStatus:
        row = await self.get_upload_row(actor, upload_id)
        receipt, asset, workflow = await read_upload(
            self.session, actor.id, str(upload_id), accepted_only=True
        )
        if row.asset_id != asset.id:
            raise AuthFailure(404, 40432, "未找到该上传记录")
        state, steps, message = upload_progress(asset, workflow)
        if state == "ready" and row.removed_at is not None:
            state, steps[-1].status, message = "failed", "skipped", "头像已从个人图库移除"
        return AvatarUploadStatus(
            upload_id=upload_id,
            status=state,
            steps=steps,
            message=message,
            item=avatar_item(row, asset, reused=receipt.reused) if state == "ready" else None,
        )

    async def _store_upload(
        self, actor: User, metadata: AvatarUpload, data: bytes | ReceivedUpload
    ) -> bool:
        if actor.must_change_password:
            raise AuthFailure(403, 40363, "请先在账号中心修改初始密码")
        limits = await self.policy()
        size = data.size if isinstance(data, ReceivedUpload) else len(data)
        if size > limits.max_bytes:
            raise AuthFailure(413, 41365, "头像文件超过当前上传限制")
        allowed = await self.accounts.auth.repo.consume_limit(
            "avatar-upload:" + str(actor.id),
            max(20, limits.daily_uploads * 3),
            3600,
            datetime.now(UTC),
        )
        await self.session.commit()
        if not allowed:
            raise AuthFailure(429, 42901, "尝试次数较多，请稍后再试")
        normalized = await asyncio.to_thread(normalize_avatar, data, limits.max_edge)
        identity = uuid5(actor.id, str(metadata.upload_id))
        signature = await asyncio.to_thread(avatar_signature, metadata.filename, data)
        async with media_operation(self.session, f"avatar-user:{actor.id}") as work:
            row = await work.get(UserAvatar, identity)
            repeated = row is not None and row.asset_id is not None
            if row is not None:
                if row.signature != signature:
                    raise AuthFailure(409, 40930, "该上传标识已经用于其他文件")
                if row.removed_at is not None:
                    asset = await work.get(MediaAsset, row.asset_id) if row.asset_id else None
                    if asset is not None and asset.status == "failed":
                        return repeated
                    raise AuthFailure(410, 41065, "头像已从个人图库移除，请重新上传")
            else:
                owner = await work.get(User, actor.id)
                if owner is None or not owner.active or owner.auth_version != actor.auth_version:
                    raise AuthFailure(401, 40101, "请先登录")
                policy = await work.get(AvatarPolicy, 1)
                assert policy is not None
                now = datetime.now(UTC)
                start = now.replace(hour=0, minute=0, second=0, microsecond=0)
                count = await work.scalar(
                    select(func.count())
                    .select_from(UserAvatar)
                    .where(UserAvatar.user_id == actor.id, UserAvatar.removed_at.is_(None))
                )
                today = await work.scalar(
                    select(func.count())
                    .select_from(UserAvatar)
                    .where(UserAvatar.user_id == actor.id, UserAvatar.created_at >= start)
                )
                if (count or 0) >= policy.retained_images:
                    raise AuthFailure(409, 40966, "个人头像图库已满，请先移除不再需要的图片")
                if (today or 0) >= policy.daily_uploads:
                    raise AuthFailure(429, 42962, "今日头像上传次数已用完，请明天再试")
                if size > policy.max_bytes or limits.max_edge > policy.max_edge:
                    raise AuthFailure(409, 40965, "头像上传限制已被修改，请重新读取")
                row = UserAvatar(
                    id=identity,
                    user_id=actor.id,
                    filename=metadata.filename,
                    signature=signature,
                    created_at=now,
                )
                work.add(row)
            # A failed storage operation retains a durable reservation. Same upload_id retries it.
            await work.commit()
        if not repeated:
            await publish(
                MediaService(self.session, self.config),
                normalized,
                "image/webp",
                "webp",
                "avatar-" + metadata.upload_id.hex[:12] + ".webp",
                str(metadata.upload_id),
                actor.id,
                "avatar",
            )
        return repeated

    async def remove(
        self, actor: User, avatar_id: UUID, operation_id: UUID, *, owner: User | None = None
    ) -> None:
        owner = owner or actor
        payload = {"owner_id": str(owner.id), "avatar_id": str(avatar_id)}
        async with media_operation(self.session, f"avatar-user:{owner.id}") as work:
            operations = AccountOperations(work, self.accounts.auth.password_limiter)
            if await operations.read(operation_id, actor.id, "avatar_remove", payload) is not None:
                return
            row = await work.get(UserAvatar, avatar_id)
            if row is None or row.user_id != owner.id:
                raise AuthFailure(404, 40465, "头像不存在")
            current = await work.get(User, owner.id, with_for_update=True)
            if current and current.avatar_id == row.id:
                raise AuthFailure(409, 40967, "请先更换或清除当前头像，再从图库移除")
            await lock_references(work)
            row.removed_at = row.removed_at or datetime.now(UTC)
            work.add(
                AuthAuditEvent(
                    user_id=actor.id,
                    target_user_id=owner.id,
                    action="avatar_removed",
                    created_at=datetime.now(UTC),
                    details={"avatar_id": str(row.id)},
                )
            )
            await operations.remember(
                operation_id, actor.id, "avatar_remove", payload, {"done": True}
            )
            await work.commit()
