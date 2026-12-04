"""A partial HTTP body and a missing receipt must remain distinguishable in access logs."""

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode
from uuid import uuid4, uuid5

import pytest
from starlette.datastructures import Headers
from starlette.types import Message, Scope

from app.core.config import Settings
from app.core.process_logging import RuntimeLogFormatter
from app.entrypoints.api import create_app
from app.modules.auth.service import AuthFailure
from app.modules.media.schemas import MediaUploadStatus
from app.modules.media.service import MediaService
from app.modules.media.upload_schemas import DEFAULT_UPLOAD_LIMITS
from app.modules.settings.router import access


@pytest.mark.anyio
@pytest.mark.parametrize(
    "scenario", ["interrupted", "processing", "storage_error", "receipt_missing"]
)
async def test_media_upload_request_log(
    scenario: str,
    test_settings: Settings,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    origin = "https://admin.example"
    test_settings.cors.allowed_origins = [origin]
    app = create_app(test_settings)
    actor, upload_id = uuid4(), uuid4()
    app.dependency_overrides[access] = lambda: SimpleNamespace(
        actor=SimpleNamespace(id=actor), service=SimpleNamespace(session=None, config=test_settings)
    )
    monkeypatch.setattr(
        MediaService, "upload_limits", AsyncMock(return_value=DEFAULT_UPLOAD_LIMITS)
    )
    status = MediaUploadStatus(upload_id=upload_id, status="processing", steps=[])
    store = AsyncMock(return_value=status)
    if scenario == "storage_error":
        store.side_effect = OSError("private-storage-information")
    monkeypatch.setattr(MediaService, "start_upload_media", store)
    monkeypatch.setattr(
        MediaService,
        "upload_status",
        AsyncMock(side_effect=AuthFailure(404, 40432, "未找到该上传记录")),
    )
    receipt = scenario == "receipt_missing"
    events: list[Message] = [{"type": "http.request", "body": b"four", "more_body": True}]
    events.append(
        {"type": "http.disconnect"}
        if scenario == "interrupted"
        else {"type": "http.request", "body": b"more", "more_body": False}
    )
    query = {"upload_id": str(upload_id)}
    if not receipt:
        query.update(filename="private-file-name.jpg", defer="true")
    scope: Scope = {
        "type": "http",
        "method": "GET" if receipt else "POST",
        "path": "/v1/admin/media/upload",
        "query_string": urlencode(query).encode(),
        "headers": [
            (b"origin", origin.encode()),
            (b"content-type", b"application/octet-stream"),
            (b"content-length", b"8"),
        ],
    }
    messages: list[Message] = []

    async def send(message: Message) -> None:
        messages.append(message)

    async def receive() -> Message:
        return events.pop(0)

    caplog.set_level(logging.INFO, logger="uvicorn.error.everunfold.http")
    await app(scope, receive, send)
    headers = Headers(scope=messages[0])
    assert headers["access-control-allow-origin"] == origin
    assert "X-Request-ID" in headers["access-control-expose-headers"].split(", ")
    records = [r for r in caplog.records if hasattr(r, "http_access")]
    assert len(records) == 1
    line = RuntimeLogFormatter().format(records[0])
    assert "private-" not in line
    fields = json.loads(line)
    assert fields["upload_id"] == str(upload_id)
    assert fields["receipt_id"] == str(uuid5(actor, str(upload_id)))
    assert fields["request_id"] == headers["x-request-id"]
    if receipt:
        assert fields["status"] == 404 and fields["upload_phase"] == "receipt"
        assert fields["error_code"] == 40432 and "received_bytes" not in fields
        return
    assert fields["declared_bytes"] == 8
    assert 0 <= fields["last_progress_ms"] <= fields["duration_ms"]
    if scenario == "interrupted":
        store.assert_not_awaited()
        assert messages[0]["status"] == fields["status"] == 499
        assert fields["outcome"] == "aborted" and fields["upload_phase"] == "receiving"
        assert fields["received_bytes"] == 4
        assert not any("Unhandled request error" in r.getMessage() for r in caplog.records)
    else:
        store.assert_awaited_once()
        assert fields["received_bytes"] == 8
        if scenario == "storage_error":
            assert fields["status"] == 503 and fields["upload_phase"] == "storing"
            assert fields["error_type"] == "OSError"
        else:
            assert fields["status"] == 200 and fields["upload_phase"] == "processing"
