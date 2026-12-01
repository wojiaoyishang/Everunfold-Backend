"""Bounded streaming to one configured receiver and strict application receipts."""

import asyncio
import json
import os
import stat
from collections.abc import AsyncIterator
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote

import httpx2 as httpx

from app.modules.media.storage import LocalObjectStorage
from app.modules.settings.media_mirror_targets import Destination

from .models import MediaMirrorDelivery

OBJECTS_PATH = "/internal/plugins/core.media-mirror/v1/objects/"
MAX_RESPONSE_BYTES = 8192
CHUNK_SIZE = 256 * 1024


async def chunks(file: BinaryIO) -> AsyncIterator[bytes]:
    while data := await asyncio.to_thread(file.read, CHUNK_SIZE):
        yield data


def object_url(receiver: str, key: str) -> str:
    return receiver + OBJECTS_PATH + "/".join(quote(part, safe="") for part in key.split("/"))


async def receipt(
    response: httpx.Response, row: MediaMirrorDelivery, *, full_sync: bool = False
) -> str | None:
    if response.status_code not in {200, 409}:
        return f"receiver_http_{response.status_code}"
    body = bytearray()
    async for part in response.aiter_raw(chunk_size=MAX_RESPONSE_BYTES):
        body.extend(part)
        if len(body) > MAX_RESPONSE_BYTES:
            return "invalid_receipt"
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        return "invalid_receipt"
    if not isinstance(data, dict):
        return "invalid_receipt"
    if response.status_code == 409:
        return "missing_object" if data.get("error") == "missing_object" else "receiver_conflict"
    if (
        data.get("event_id") == str(row.event_id)
        and type(data.get("revision")) is int
        and data["revision"] == row.revision
        and data.get("outcome") in ("applied", "duplicate", "stale")
    ):
        if (full_sync or row.operation == "put") and data["outcome"] == "stale":
            return "receiver_stale_receipt"
        return None
    return "invalid_receipt"


async def exchange(
    client: httpx.AsyncClient,
    row: MediaMirrorDelivery,
    target: Destination,
    path: Path,
    *,
    full_sync: bool = False,
) -> str | None:
    url = object_url(target.origin, row.object_key)
    headers = {
        "Authorization": f"Bearer {target.token}",
        "Accept-Encoding": "identity",
        "X-Everunfold-Node": row.node_id,
        "X-Everunfold-Source-Epoch": str(row.source_epoch),
        "X-Everunfold-Revision": str(row.revision),
        "X-Everunfold-Event-Id": str(row.event_id),
        "X-Everunfold-Sha256": row.sha256,
    }
    if target.receive_directory:
        headers["X-Everunfold-Mirror-Location"] = target.receive_directory
    if row.operation == "delete":
        async with client.stream("DELETE", url, headers=headers) as response:
            return await receipt(response, row)
    headers["X-Everunfold-Visibility"] = row.visibility
    if row.operation == "visibility" and not full_sync:
        async with client.stream("PATCH", url, headers=headers) as response:
            error = await receipt(response, row)
        if error != "missing_object":
            return error
    headers.update(
        {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(row.size),
            "X-Everunfold-Mime": row.mime,
            "X-Everunfold-Filename": quote(row.filename, safe=""),
        }
    )
    descriptor = os.open(
        path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    with os.fdopen(descriptor, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != row.size:
            return "source_size_changed"
        async with client.stream("PUT", url, headers=headers, content=chunks(file)) as response:
            return await receipt(response, row, full_sync=full_sync)


async def send(
    client: httpx.AsyncClient,
    row: MediaMirrorDelivery,
    target: Destination,
    storage: LocalObjectStorage,
    timeout: int,
    *,
    full_sync: bool = False,
) -> str | None:
    try:
        async with asyncio.timeout(timeout):
            return await exchange(
                client, row, target, storage.path(row.object_key), full_sync=full_sync
            )
    except FileNotFoundError:
        return "source_missing"
    except OSError:
        return "source_unreadable"
    except TimeoutError:
        return "receiver_timeout"
    except httpx.TimeoutException:
        return "receiver_timeout"
    except httpx.HTTPError:
        return "receiver_connection_failed"
    except ValueError:
        return "invalid_source_metadata"
