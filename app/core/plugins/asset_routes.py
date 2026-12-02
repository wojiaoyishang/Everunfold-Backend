"""Serve public assets of locally installed backend plugins without loading code."""

from email.utils import parsedate_to_datetime

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse

from app.core.plugins.assets import public_asset
from app.core.plugins.loader import plugin_catalog

router = APIRouter()
CACHE = {
    "Cache-Control": "public, max-age=300",
    "Access-Control-Allow-Origin": "*",
    "X-Content-Type-Options": "nosniff",
}
INLINE_TYPES = {
    ".avif": "image/avif",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}


ATTACHMENT_TYPES = {
    ".pdf": "application/pdf",
    ".zip": "application/zip",
    ".txt": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".json": "application/json",
}


def unchanged(request: Request, modified: float, etag: str) -> bool:
    if "range" in request.headers:
        return False
    if tags := request.headers.get("if-none-match"):
        return any(tag.strip().removeprefix("W/") in {"*", etag} for tag in tags.split(","))
    since = request.headers.get("if-modified-since")
    if since:
        try:
            return int(modified) <= parsedate_to_datetime(since).timestamp()
        except (ValueError, OverflowError, TypeError):
            pass
    return False


@router.api_route(
    "/plugin-assets/{plugin_id}/{relative:path}", methods=["GET", "HEAD"], include_in_schema=False
)
def plugin_asset(request: Request, plugin_id: str, relative: str) -> Response:
    catalog = plugin_catalog()
    folder = (
        catalog.directory(plugin_id)
        if any(item.info.id == plugin_id for item in catalog.plugins)
        else None
    )
    try:
        path = public_asset(folder, relative) if folder else None
        stat = path.stat() if path else None
    except OSError:
        path, stat = None, None
    if path is None or stat is None:
        return Response(status_code=404, headers={"Cache-Control": "no-store"})
    mime = INLINE_TYPES.get(path.suffix.lower())
    headers = dict(CACHE)
    if mime == "image/svg+xml":
        headers["Content-Security-Policy"] = (
            "sandbox; default-src 'none'; style-src 'unsafe-inline'"
        )
    response = FileResponse(
        path,
        stat_result=stat,
        headers=headers,
        media_type=mime or ATTACHMENT_TYPES.get(path.suffix.lower(), "application/octet-stream"),
        filename=None if mime else path.name,
    )
    if unchanged(request, stat.st_mtime, response.headers["etag"]):
        return Response(
            status_code=304, headers={**headers, "Last-Modified": response.headers["last-modified"]}
        )
    return response
