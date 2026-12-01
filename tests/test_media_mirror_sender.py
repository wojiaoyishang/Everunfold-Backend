"""A successful HTTP status alone cannot acknowledge a media delivery."""

import asyncio
import hashlib
import json
from pathlib import Path
from uuid import uuid4

import httpx2 as httpx
import pytest
from pydantic import ValidationError

from app.core.config import FrontendConfig, MediaMirrorConfig
from app.modules.media.storage import LocalObjectStorage
from app.modules.settings.media_mirror_targets import Destination
from app.plugins.media_mirror_sender.models import MediaMirrorDelivery
from app.plugins.media_mirror_sender.transport import OBJECTS_PATH, send

PAYLOAD = b"original bytes"
OBJECT_KEY = "2026/11/4028da42-d4ba-4b3e-90c1-f545e6fdd52f/original.pdf"


def delivery(operation: str) -> MediaMirrorDelivery:
    return MediaMirrorDelivery(
        node_id="frontend-b",
        source_epoch=uuid4(),
        object_key=OBJECT_KEY,
        event_id=uuid4(),
        revision=3,
        mime="application/pdf",
        filename="说明.pdf",
        size=len(PAYLOAD),
        sha256=hashlib.sha256(PAYLOAD).hexdigest(),
        visibility="ready",
        operation=operation,
    )


def response(status: int, payload: dict[str, object]) -> httpx.Response:
    return httpx.Response(status, stream=httpx.ByteStream(json.dumps(payload).encode()))


def test_restore_resends_the_original_if_the_receiver_needs_it(tmp_path: Path) -> None:
    storage = LocalObjectStorage(tmp_path / "uploads")
    row = delivery("visibility")
    storage.publish(OBJECT_KEY, PAYLOAD, row.sha256)
    target = Destination("http://127.0.0.1:3001", "fixture-token-" + "x" * 40)
    requests: list[httpx.Request] = []

    async def receive(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.path == OBJECTS_PATH + OBJECT_KEY
        assert request.headers["Authorization"].startswith("Bearer fixture-token-")
        assert request.headers["X-Everunfold-Node"] == row.node_id
        assert request.headers["X-Everunfold-Source-Epoch"] == str(row.source_epoch)
        assert request.headers["X-Everunfold-Sha256"] == row.sha256
        if request.method == "PATCH":
            assert request.content == b""
            return response(409, {"error": "missing_object"})
        assert request.headers["Content-Length"] == str(len(PAYLOAD))
        assert request.headers["X-Everunfold-Filename"] == "%E8%AF%B4%E6%98%8E.pdf"
        assert request.headers["X-Everunfold-Visibility"] == "ready"
        assert request.content == PAYLOAD
        return response(200, {"event_id": str(row.event_id), "revision": 3, "outcome": "applied"})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
            assert await send(client, row, target, storage, 10) is None

    asyncio.run(run())
    assert [item.method for item in requests] == ["PATCH", "PUT"]


def test_only_an_exact_receipt_completes_a_delete(tmp_path: Path) -> None:
    row = delivery("delete")
    target = Destination("https://frontend.example", "x" * 43)

    async def receive(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.content == b""
        return response(200, {"event_id": str(uuid4()), "revision": 3, "outcome": "applied"})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
            assert (
                await send(client, row, target, LocalObjectStorage(tmp_path / "uploads"), 10)
                == "invalid_receipt"
            )

    asyncio.run(run())


def test_full_sync_puts_the_body_and_does_not_count_a_stale_receipt(tmp_path: Path) -> None:
    row = delivery("visibility")
    storage = LocalObjectStorage(tmp_path / "uploads")
    storage.publish(OBJECT_KEY, PAYLOAD, row.sha256)
    target = Destination("https://frontend.example", "x" * 43)
    replies = iter(["stale", "stale", "duplicate"])
    methods: list[str] = []

    async def receive(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "PUT":
            assert request.content == PAYLOAD
        return response(
            200,
            {"event_id": str(row.event_id), "revision": row.revision, "outcome": next(replies)},
        )

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
            assert await send(client, row, target, storage, 5) is None
            assert (
                await send(client, row, target, storage, 5, full_sync=True)
                == "receiver_stale_receipt"
            )
            assert await send(client, row, target, storage, 5, full_sync=True) is None

    asyncio.run(run())
    assert methods == ["PATCH", "PUT", "PUT"]


def test_upload_put_never_counts_an_exact_but_stale_receipt(tmp_path: Path) -> None:
    row = delivery("put")
    storage = LocalObjectStorage(tmp_path / "uploads")
    storage.publish(OBJECT_KEY, PAYLOAD, row.sha256)
    target = Destination("https://frontend.example", "x" * 43)
    replies = iter(["stale", "applied", "duplicate"])

    async def receive(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT" and request.content == PAYLOAD
        return response(
            200, {"event_id": str(row.event_id), "revision": row.revision, "outcome": next(replies)}
        )

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
            assert await send(client, row, target, storage, 5) == "receiver_stale_receipt"
            assert await send(client, row, target, storage, 5) is None
            assert await send(client, row, target, storage, 5) is None

    asyncio.run(run())


def test_upload_failure_policy_is_explicit() -> None:
    assert MediaMirrorConfig().upload_failure_policy == "continue"
    assert MediaMirrorConfig(upload_failure_policy="rollback").upload_failure_policy == "rollback"
    with pytest.raises(ValidationError):
        MediaMirrorConfig.model_validate({"upload_failure_policy": "ignore"})


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "http://10.2.3.4",
        "https://example.com/path",
        "https://user@example.com",
        "https://example.com?key=1",
        "https://example.com?",
        "https://example.com/#",
        "https://*.example.com",
        "https://0.0.0.0",
        "https://example.com:0",
    ],
)
def test_receiver_origin_validation(url: str) -> None:
    with pytest.raises(ValidationError):
        FrontendConfig(
            settings_receiver_url=url,
            nextjs_to_fastapi_token_env="IN_TOKEN",
            fastapi_to_nextjs_token_env="OUT_TOKEN",
        )
