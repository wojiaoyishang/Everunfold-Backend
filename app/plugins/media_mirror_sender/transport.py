"""Bounded streaming to one configured receiver and strict application receipts."""

import asyncio
import json
import os
import re
import stat
from collections.abc import AsyncIterator
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote

import httpx2 as httpx

from app.core.config import MediaMirrorTarget
from app.modules.media.storage import LocalObjectStorage

from .models import MediaMirrorDelivery

OBJECTS_PATH = "/internal/plugins/core.media-mirror/v1/objects/"
MAX_RESPONSE_BYTES = 8192
CHUNK_SIZE = 256 * 1024
_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]{32,256}=*")


async def chunks(file: BinaryIO) -> AsyncIterator[bytes]:
    while data := await asyncio.to_thread(file.read, CHUNK_SIZE):
        yield data


def object_url(receiver: str, key: str) -> str:
    return receiver + OBJECTS_PATH + "/".join(quote(part, safe="") for part in key.split("/"))


async def receipt(response: httpx.Response, row: MediaMirrorDelivery) -> str | None:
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
        return None
    return "invalid_receipt"


async def exchange(
    client: httpx.AsyncClient,
    row: MediaMirrorDelivery,
    target: MediaMirrorTarget,
    path: Path,
    token: str,
) -> str | None:
    url = object_url(target.receiver_url, row.object_key)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept-Encoding": "identity",
        "X-Everunfold-Node": row.node_id,
        "X-Everunfold-Source-Epoch": str(row.source_epoch),
        "X-Everunfold-Revision": str(row.revision),
        "X-Everunfold-Event-Id": str(row.event_id),
        "X-Everunfold-Sha256": row.sha256,
    }
    if row.operation == "delete":
        async with client.stream("DELETE", url, headers=headers) as response:
            return await receipt(response, row)
    headers["X-Everunfold-Visibility"] = row.visibility
    if row.operation == "visibility":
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
            return await receipt(response, row)


async def send(
    client: httpx.AsyncClient,
    row: MediaMirrorDelivery,
    target: MediaMirrorTarget,
    storage: LocalObjectStorage,
    timeout: int,
) -> str | None:
    token = os.environ.get(target.token_env, "")
    if not _TOKEN.fullmatch(token) or len(token) > 256:
        return "token_unconfigured"
    try:
        async with asyncio.timeout(timeout):
            return await exchange(client, row, target, storage.path(row.object_key), token)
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
