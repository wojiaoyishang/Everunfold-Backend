"""Only positively validated formats render inline; all other bytes are attachments."""

import re
from mmap import ACCESS_READ, mmap
from pathlib import PurePosixPath
from typing import Any, Literal

from app.modules.media.media_validation import validate_media, validate_video
from app.modules.media.receive import ReceivedUpload
from app.modules.media.upload_limits import require_upload_size
from app.modules.media.upload_schemas import DEFAULT_UPLOAD_LIMITS, MediaUploadLimits
from app.modules.media.validation import validate_icon


def media_kind(mime: str) -> Literal["image", "video", "file"]:
    return (
        "image" if mime.startswith("image/") else "video" if mime.startswith("video/") else "file"
    )


def validate_upload(
    data: bytes | ReceivedUpload,
    filename: str,
    purpose: str,
    limits: MediaUploadLimits = DEFAULT_UPLOAD_LIMITS,
) -> tuple[str, str, dict[str, Any] | None]:
    if isinstance(data, ReceivedUpload):
        size = data.size
        with data.path.open("rb") as stream:
            header = stream.read(12)
    else:
        size = len(data)
        header = data[:12]

    def read_bytes() -> bytes:
        return data.path.read_bytes() if isinstance(data, ReceivedUpload) else data

    if purpose == "icon":
        require_upload_size(size, limits.icon_mb)
        _, mime, extension = validate_icon(read_bytes(), limits)
        return mime, extension, None
    extension = PurePosixPath(filename.replace("\\", "/")).suffix.lower().lstrip(".")
    if (
        purpose == "font"
        or extension in {"woff2", "woff", "ttf", "otf"}
        or header[:4] in {b"wOF2", b"wOFF", b"OTTO", b"\x00\x01\x00\x00"}
    ):
        from app.modules.media.fonts import inspect_font

        require_upload_size(size, limits.font_mb, code=41331)
        return inspect_font(read_bytes(), limits.font_mb)
    known = extension in {"png", "jpg", "jpeg", "webp", "svg", "mp4", "webm"}
    signature = (
        header.startswith((b"\x89PNG", b"\xff\xd8", b"\x1a\x45\xdf\xa3"))
        or header[4:8] == b"ftyp"
        or header[8:12] == b"WEBP"
    )
    if known or signature:
        if isinstance(data, ReceivedUpload):
            if header[4:8] == b"ftyp" or header.startswith(b"\x1a\x45\xdf\xa3"):
                require_upload_size(size, limits.video_mb)
                with (
                    data.path.open("rb") as stream,
                    mmap(stream.fileno(), 0, access=ACCESS_READ) as mapped,
                ):
                    mime, extension = validate_video(mapped)
                    return mime, extension, None
            require_upload_size(size, max(limits.image_mb, limits.svg_mb))
        mime, extension = validate_media(read_bytes(), limits)
        return mime, extension, None
    require_upload_size(size, limits.file_mb)
    return (
        "application/octet-stream",
        extension if re.fullmatch(r"[a-z0-9]{1,12}", extension) else "bin",
        None,
    )
