"""Only positively validated formats render inline; all other bytes are attachments."""

import base64
import re
from pathlib import PurePosixPath
from typing import Any, Literal

from app.modules.media.media_validation import validate_media
from app.modules.media.upload_limits import require_upload_size
from app.modules.media.upload_schemas import DEFAULT_UPLOAD_LIMITS, MediaUploadLimits
from app.modules.media.validation import validate_icon


def media_kind(mime: str) -> Literal["image", "video", "file"]:
    return (
        "image" if mime.startswith("image/") else "video" if mime.startswith("video/") else "file"
    )


def validate_upload(
    data: bytes,
    filename: str,
    purpose: str,
    limits: MediaUploadLimits = DEFAULT_UPLOAD_LIMITS,
) -> tuple[str, str, dict[str, Any] | None]:
    if purpose == "icon":
        require_upload_size(len(data), limits.icon_mb)
        _, mime, extension = validate_icon(base64.b64encode(data).decode("ascii"), limits)
        return mime, extension, None
    extension = PurePosixPath(filename.replace("\\", "/")).suffix.lower().lstrip(".")
    if (
        purpose == "font"
        or extension in {"woff2", "woff", "ttf", "otf"}
        or data[:4] in {b"wOF2", b"wOFF", b"OTTO", b"\x00\x01\x00\x00"}
    ):
        from app.modules.media.fonts import inspect_font

        return inspect_font(data, limits.font_mb)
    known = extension in {"png", "jpg", "jpeg", "webp", "svg", "mp4", "webm"}
    signature = (
        data.startswith((b"\x89PNG", b"\xff\xd8", b"\x1a\x45\xdf\xa3"))
        or data[4:8] == b"ftyp"
        or data[8:12] == b"WEBP"
    )
    if known or signature:
        mime, extension = validate_media(data, limits)
        return mime, extension, None
    require_upload_size(len(data), limits.file_mb)
    return (
        "application/octet-stream",
        extension if re.fullmatch(r"[a-z0-9]{1,12}", extension) else "bin",
        None,
    )
