"""Private avatar picker/upload without granting access to the administration media library."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request

from app.core.responses import JSONResponseSuccess
from app.core.schemas import ErrorResponse, PublicResponse
from app.modules.auth.accounts_router import Authorized, Manager
from app.modules.auth.avatar_schemas import (
    AvatarCatalog,
    AvatarItem,
    AvatarPolicySave,
    AvatarPolicyState,
    AvatarRemove,
    AvatarUploadRequest,
    AvatarUploadStatus,
)
from app.modules.auth.avatar_service import AvatarService
from app.modules.auth.router import auth_runtime
from app.modules.auth.service import AuthFailure
from app.modules.media.receive import receive_upload
from app.modules.media.upload_access import (
    receipt_access_fields,
    upload_access_fields,
    upload_chunks,
)
from app.modules.media.upload_schemas import UploadStatusQuery

router = APIRouter(
    prefix="/v1",
    tags=["account-avatars"],
    responses={
        status: {"model": ErrorResponse}
        for status in (401, 403, 404, 409, 413, 415, 422, 429, 500, 503)
    },
)


@router.get("/account/avatars", response_model=PublicResponse[AvatarCatalog])
async def avatars(request: Request, ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await AvatarService(ctx.service, auth_runtime(request).settings).catalog(ctx.actor)
    )


@router.post(
    "/account/avatars/upload", response_model=PublicResponse[AvatarItem | AvatarUploadStatus]
)
async def upload(
    request: Request, metadata: Annotated[AvatarUploadRequest, Query()], ctx: Authorized
) -> JSONResponseSuccess:
    fields = upload_access_fields(request, ctx.actor.id, str(metadata.upload_id), "receiving")
    if (
        request.headers.get("content-type", "").split(";", 1)[0].lower()
        != "application/octet-stream"
    ):
        raise AuthFailure(415, 41530, "请上传文件原始字节")
    service = AvatarService(ctx.service, auth_runtime(request).settings)
    limits = await service.policy()
    # Authentication precedes a bounded stream; there is no media-management dependency here.
    await ctx.service.session.commit()

    def check_size(size: int) -> None:
        if size > limits.max_bytes:
            raise AuthFailure(413, 41365, "头像文件超过当前上传限制")

    # Only normalized avatar bytes can become a recoverable media original.
    async with receive_upload(
        service.config.uploads_directory, None, upload_chunks(request, fields), check_size
    ) as data:
        fields["upload_phase"] = "storing"
        if metadata.defer:
            status = await service.start_upload(ctx.actor, metadata, data)
            fields["upload_phase"] = status.status
            return JSONResponseSuccess(
                data=status,
                headers={"Cache-Control": "private, no-store"},
            )
        item = await service.upload(ctx.actor, metadata, data)
        fields["upload_phase"] = "ready"
        return JSONResponseSuccess(data=item)


@router.get("/account/avatars/upload", response_model=PublicResponse[AvatarUploadStatus])
async def upload_status(
    request: Request, query: Annotated[UploadStatusQuery, Query()], ctx: Authorized
) -> JSONResponseSuccess:
    fields = receipt_access_fields(request, ctx.actor.id, query)
    status = await AvatarService(ctx.service, auth_runtime(request).settings).upload_status(
        ctx.actor, query.upload_id
    )
    fields["upload_status"] = status.status
    return JSONResponseSuccess(
        data=status,
        headers={"Cache-Control": "private, no-store"},
    )


@router.post("/account/avatars/remove", response_model=PublicResponse[AvatarCatalog])
async def remove(payload: AvatarRemove, request: Request, ctx: Authorized) -> JSONResponseSuccess:
    service = AvatarService(ctx.service, auth_runtime(request).settings)
    await service.remove(ctx.actor, payload.avatar_id, payload.operation_id)
    return JSONResponseSuccess(data=await service.catalog(ctx.actor))


@router.get("/admin/users/avatar-policy", response_model=PublicResponse[AvatarPolicyState])
async def policy(request: Request, ctx: Manager) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await AvatarService(ctx.service, auth_runtime(request).settings).policy()
    )


@router.patch("/admin/users/avatar-policy", response_model=PublicResponse[AvatarPolicyState])
async def save_policy(
    payload: AvatarPolicySave, request: Request, ctx: Manager
) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await AvatarService(ctx.service, auth_runtime(request).settings).save_policy(
            ctx.actor, payload
        )
    )


@router.get("/admin/users/{user_id}/avatars", response_model=PublicResponse[AvatarCatalog])
async def user_avatars(user_id: UUID, request: Request, ctx: Manager) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await AvatarService(ctx.service, auth_runtime(request).settings).catalog(
            await ctx.service.target(user_id)
        )
    )


@router.post("/admin/users/{user_id}/avatars/remove", response_model=PublicResponse[AvatarCatalog])
async def remove_user_avatar(
    user_id: UUID, payload: AvatarRemove, request: Request, ctx: Manager
) -> JSONResponseSuccess:
    owner = await ctx.service.target(user_id)
    if owner.role == "admin" and ctx.actor.role != "admin":
        raise AuthFailure(403, 40360, "不能修改管理员账号")
    service = AvatarService(ctx.service, auth_runtime(request).settings)
    await service.remove(ctx.actor, payload.avatar_id, payload.operation_id, owner=owner)
    return JSONResponseSuccess(data=await service.catalog(owner))
