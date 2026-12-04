"""Authenticated management and read-only serving of committed public icon originals."""

from time import perf_counter
from typing import Annotated
from urllib.parse import quote
from uuid import UUID, uuid5

from fastapi import APIRouter, Query, Request
from sqlalchemy import func, null, select
from starlette.requests import ClientDisconnect
from starlette.responses import FileResponse, RedirectResponse, Response

from app.core.responses import JSONResponseSuccess
from app.core.schemas import ErrorResponse, PublicResponse
from app.modules.auth.router import auth_runtime
from app.modules.auth.service import AuthFailure
from app.modules.content.models import SiteSettings
from app.modules.media.fonts import FontCatalog, font_stylesheet, query_fonts
from app.modules.media.management import MediaManagement
from app.modules.media.models import MediaAsset
from app.modules.media.removal import MediaRemovalService
from app.modules.media.schemas import (
    IconAsset,
    IconCatalog,
    IconQuery,
    IconUpload,
    MediaCatalog,
    MediaDetails,
    MediaEdit,
    MediaItem,
    MediaLookup,
    MediaQuery,
    MediaRemoval,
    MediaRemovalIntent,
    MediaRemovalPreview,
    MediaRemove,
    MediaUpdate,
    MediaUploadRequest,
    MediaUploadStatus,
)
from app.modules.media.service import MediaService
from app.modules.media.storage import LocalObjectStorage
from app.modules.media.upload_limits import require_upload_size
from app.modules.media.upload_schemas import MediaUploadOptions, UploadStatusQuery
from app.modules.media.upload_workflow import registered_step_labels
from app.modules.settings.cdn_schemas import MANAGED_KEY, STORE_KEY, effective_cdn
from app.modules.settings.extensions_schemas import ExtensionPreferences
from app.modules.settings.router import Authorized

router = APIRouter(
    tags=["media"],
    responses={
        status: {"model": ErrorResponse} for status in (401, 403, 404, 409, 413, 415, 422, 500, 503)
    },
)


@router.post("/v1/admin/fonts/query", response_model=PublicResponse[FontCatalog])
async def fonts(query: IconQuery, ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await query_fonts(ctx.service.session, ctx.service.config, query)
    )


@router.get("/v1/fonts.css", response_class=Response)
async def fonts_css(request: Request) -> Response:
    runtime = auth_runtime(request)
    async with runtime.database.session_factory() as session:
        css = await font_stylesheet(
            session, runtime.settings, media_base=request.scope.get("workspace_font_media_base")
        )
    return Response(
        css,
        media_type="text/css",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.post("/v1/admin/icons/query", response_model=PublicResponse[IconCatalog])
async def icons(query: IconQuery, ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await MediaService(ctx.service.session, ctx.service.config).catalog(query)
    )


@router.post("/v1/admin/icons/upload", response_model=PublicResponse[IconAsset])
async def upload(payload: IconUpload, ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await MediaService(ctx.service.session, ctx.service.config).upload(
            payload, ctx.actor.id
        )
    )


@router.post("/v1/admin/media/query", response_model=PublicResponse[MediaCatalog])
async def media_catalog(query: MediaQuery, ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await MediaService(ctx.service.session, ctx.service.config).catalog_media(query)
    )


@router.get("/v1/admin/media/upload-limits", response_model=PublicResponse[MediaUploadOptions])
async def media_upload_limits(ctx: Authorized) -> JSONResponseSuccess:
    session = ctx.service.session
    limits = await MediaService(session, ctx.service.config).upload_limits()
    return JSONResponseSuccess(
        data=MediaUploadOptions(
            **limits.model_dump(), plugin_steps=await registered_step_labels(session)
        ),
        headers={"Cache-Control": "private, no-store"},
    )


def upload_access_fields(
    request: Request, actor: UUID, upload_id: str, phase: str
) -> dict[str, str | int | float | None]:
    fields: dict[str, str | int | float | None] = {
        "upload_id": upload_id,
        "receipt_id": str(uuid5(actor, upload_id)),
        "upload_phase": phase,
    }
    request.state.media_upload_fields = fields
    return fields


@router.post("/v1/admin/media/upload", response_model=PublicResponse[MediaItem | MediaUploadStatus])
async def media_upload(
    request: Request, metadata: Annotated[MediaUploadRequest, Query()], ctx: Authorized
) -> JSONResponseSuccess:
    started = perf_counter()
    fields = upload_access_fields(request, ctx.actor.id, metadata.upload_id, "receiving")
    length = request.headers.get("content-length", "")
    fields.update(
        declared_bytes=int(length)
        if len(length) <= 20 and length.isascii() and length.isdigit()
        else None,
        received_bytes=0,
        last_progress_ms=None,
    )
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "application/octet-stream"
    ):
        raise AuthFailure(415, 41530, "请上传文件原始字节")
    # Authentication and CSRF are resolved before reading this bounded binary body.
    service = MediaService(ctx.service.session, ctx.service.config)
    limit = (await service.upload_limits()).stream_max_mb(metadata.purpose)
    chunks = []
    size = 0
    try:
        async for chunk in request.stream():
            if chunk:
                size += len(chunk)
                fields["received_bytes"] = size
                fields["last_progress_ms"] = round((perf_counter() - started) * 1000, 3)
                require_upload_size(size, limit)
                chunks.append(chunk)
    except ClientDisconnect as exc:
        raise AuthFailure(499, 499, "上传连接已中断") from exc

    fields["upload_phase"] = "storing"
    data = b"".join(chunks)
    if metadata.defer:
        status = await service.start_upload_media(metadata, data, ctx.actor.id)
        fields["upload_phase"] = status.status
        return JSONResponseSuccess(
            data=status,
            headers={"Cache-Control": "private, no-store"},
        )
    item = await service.upload_media(metadata, data, ctx.actor.id)
    fields["upload_phase"] = "ready"
    return JSONResponseSuccess(data=item)


@router.get("/v1/admin/media/upload", response_model=PublicResponse[MediaUploadStatus])
async def media_upload_status(
    request: Request, query: Annotated[UploadStatusQuery, Query()], ctx: Authorized
) -> JSONResponseSuccess:
    fields = upload_access_fields(request, ctx.actor.id, str(query.upload_id), "receipt")
    status = await MediaService(ctx.service.session, ctx.service.config).upload_status(
        str(query.upload_id), ctx.actor.id
    )
    fields["upload_status"] = status.status
    return JSONResponseSuccess(
        data=status,
        headers={"Cache-Control": "private, no-store"},
    )


@router.api_route("/media/{object_key:path}", methods=["GET", "HEAD"], include_in_schema=False)
@router.api_route(
    "/_cdn/origin/media/{object_key:path}",
    methods=["GET", "HEAD"],
    name="cdn_media_origin",
    include_in_schema=False,
)
async def serve(object_key: str, request: Request) -> Response:
    runtime = auth_runtime(request)
    from_origin_path = request.scope["route"].name == "cdn_media_origin"
    may_redirect = (
        not from_origin_path
        and not request.scope.get("query_string")
        and "authorization" not in request.headers
    )
    config = (
        select(
            func.jsonb_build_object(
                STORE_KEY,
                SiteSettings.data[STORE_KEY],
                MANAGED_KEY,
                SiteSettings.data[MANAGED_KEY],
                "extensions",
                SiteSettings.data["extensions"],
            )
        )
        .where(SiteSettings.id == 1)
        .scalar_subquery()
        if may_redirect
        else null()
    )
    async with runtime.database.session_factory() as session:
        result = (
            await session.execute(
                select(MediaAsset, config).where(
                    MediaAsset.object_key == object_key,
                    MediaAsset.status == "ready",
                    MediaAsset.deleted_at.is_(None),
                )
            )
        ).one_or_none()
        if result is None:
            raise AuthFailure(404, 40430, "资源不存在")
        asset, cdn_data = result
        path = LocalObjectStorage(runtime.settings.uploads_directory).path(asset.object_key)
        if not path.is_file():
            raise AuthFailure(404, 40430, "资源不存在")
        if cdn_data:
            extensions = ExtensionPreferences.model_validate(cdn_data["extensions"] or {})
            policy = effective_cdn(cdn_data, extensions)
            target = policy.media.for_asset(asset.mime, asset.object_key) if policy else ""
            if target:
                return RedirectResponse(
                    target + "/" + quote(asset.object_key, safe="/"),
                    status_code=307,
                    headers={
                        "Cache-Control": "no-store",
                        "Access-Control-Allow-Origin": "*",
                    },
                )
        return FileResponse(
            path,
            media_type=asset.mime,
            filename=asset.filename if asset.mime == "application/octet-stream" else None,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; style-src 'none'; sandbox",
                "Cache-Control": "public, max-age=3600",
                "Cross-Origin-Resource-Policy": "cross-origin",
                **({"Access-Control-Allow-Origin": "*"} if from_origin_path else {}),
            },
        )


@router.post("/v1/admin/media/detail", response_model=PublicResponse[MediaDetails])
async def media_detail(payload: MediaLookup, ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await MediaManagement(ctx.service.session, ctx.service.config).details(payload.id)
    )


@router.post("/v1/admin/media/update", response_model=PublicResponse[MediaDetails])
async def media_update(payload: MediaUpdate, ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await MediaManagement(ctx.service.session, ctx.service.config).update(
            payload, ctx.actor.id
        )
    )


@router.post("/v1/admin/media/edit", response_model=PublicResponse[MediaDetails])
async def media_edit(payload: MediaEdit, ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await MediaManagement(ctx.service.session, ctx.service.config).edit(
            payload, ctx.actor.id
        )
    )


@router.post("/v1/admin/media/remove-preview", response_model=PublicResponse[MediaRemovalPreview])
async def media_remove_preview(payload: MediaRemovalIntent, ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await MediaRemovalService(ctx.service.session, ctx.service.config).preview(payload)
    )


@router.post("/v1/admin/media/remove", response_model=PublicResponse[MediaRemoval])
async def media_remove(payload: MediaRemove, ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await MediaRemovalService(ctx.service.session, ctx.service.config).remove(
            payload, ctx.actor.id
        )
    )


@router.post("/v1/admin/media/restore", response_model=PublicResponse[MediaRemoval])
async def media_restore(payload: MediaLookup, ctx: Authorized) -> JSONResponseSuccess:
    return JSONResponseSuccess(
        data=await MediaRemovalService(ctx.service.session, ctx.service.config).restore(
            payload, ctx.actor.id
        )
    )
