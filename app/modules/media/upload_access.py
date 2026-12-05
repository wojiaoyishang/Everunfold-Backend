"""Correlate authenticated upload requests with server and optional browser observations."""

from collections.abc import AsyncIterator
from time import perf_counter
from uuid import UUID, uuid5

from starlette.requests import ClientDisconnect, Request

from app.modules.auth.service import AuthFailure
from app.modules.media.upload_schemas import UploadStatusQuery

type UploadFields = dict[str, str | int | float | None]


def upload_access_fields(request: Request, actor: UUID, upload_id: str, phase: str) -> UploadFields:
    fields: UploadFields = {
        "upload_id": upload_id,
        "receipt_id": str(uuid5(actor, upload_id)),
        "upload_phase": phase,
    }
    if phase == "receiving":
        length = request.headers.get("content-length", "")
        fields.update(
            declared_bytes=int(length)
            if len(length) <= 20 and length.isascii() and length.isdigit()
            else None,
            received_bytes=0,
            last_progress_ms=None,
        )
    request.state.media_upload_fields = fields
    return fields


def receipt_access_fields(request: Request, actor: UUID, query: UploadStatusQuery) -> UploadFields:
    fields = upload_access_fields(request, actor, str(query.upload_id), "receipt")
    # Explicit allowlist keeps future business parameters out of the access log.
    fields.update(
        query.model_dump(
            include={
                "client_file_read",
                "client_upload_phase",
                "client_sent_bytes",
                "client_file_bytes",
                "client_read_error",
            },
            exclude_none=True,
        )
    )
    return fields


async def upload_chunks(request: Request, fields: UploadFields) -> AsyncIterator[bytes]:
    started = perf_counter()
    received = 0
    try:
        async for chunk in request.stream():
            if chunk:
                received += len(chunk)
                fields["received_bytes"] = received
                fields["last_progress_ms"] = round((perf_counter() - started) * 1000, 3)
                yield chunk
    except ClientDisconnect as exc:
        raise AuthFailure(499, 499, "上传连接已中断") from exc
