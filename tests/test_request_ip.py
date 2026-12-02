import json
import logging
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.core.process_logging import RuntimeLogFormatter
from app.core.request_ip import IPReport, SavedRequestIPPolicy, ip_report
from app.entrypoints.api import create_app
from app.modules.auth.service import AuthFailure


def report(peer: str, source: str, fallback: str, **headers: str) -> IPReport:
    scope = Request(
        {
            "type": "http",
            "client": (peer, 80),
            "headers": [
                (key.replace("_", "-").encode(), value.encode()) for key, value in headers.items()
            ],
        }
    ).scope
    policy = SavedRequestIPPolicy.model_validate(
        {"source": source, "fallback": fallback, "trusted_proxies": ["10.0.0.0/24"], "revision": 3}
    )
    return ip_report(scope, policy, True)


def test_untrusted_peer_supersedes_valid_header_values() -> None:
    observation = report("203.0.113.10", "x-real-ip", "peer", x_real_ip="192.0.2.7")
    assert observation["client_ip"] == "203.0.113.10"
    assert observation["client_ip_source"] == "peer"
    assert observation["x_real_ip"] == ["192.0.2.7"]
    assert observation["trusted_proxy"] is False


def test_forwarding_chain_and_fallback() -> None:
    observation = report(
        "::ffff:10.0.0.1",
        "forwarded",
        "x-real-ip",
        forwarded=(
            'for=192.0.2.100, for="[2001:db8::2]:443";host="note; for=192.0.2.9", for=10.0.0.2'
        ),
        x_real_ip="192.0.2.7",
    )
    assert observation["peer_ip"] == "10.0.0.1"
    assert observation["forwarded"] == ["192.0.2.100", "2001:db8::2", "10.0.0.2"]
    assert observation["client_ip"] == "2001:db8::2"
    assert observation["ip_policy_revision"] == 3

    broken = report(
        "10.0.0.1",
        "x-forwarded-for",
        "x-real-ip",
        x_forwarded_for="192.0.2.100, unknown, 10.0.0.2",
        x_real_ip="192.0.2.7",
    )
    assert broken["client_ip"] == "192.0.2.7"
    assert broken["client_ip_source"] == "x-real-ip"
    assert broken["x_forwarded_for"] == ["192.0.2.100", None, "10.0.0.2"]
    assert report("10.0.0.1", "x-forwarded-for", "none")["client_ip"] is None


def test_http_error_log_fields_omit_credentials(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("EVERUNFOLD_LOG_FORMAT", raising=False)
    app = create_app()
    caplog.set_level(logging.INFO, logger="uvicorn.error.everunfold.http")
    with TestClient(app, client=("203.0.113.10", 1234)) as client:
        response = client.get(
            "/missing?token=querysecret",
            headers={
                "X-Real-IP": "192.0.2.7",
                "Authorization": "Bearer bodysecret",
                "User-Agent": "Everunfold-Log-Test/1.0",
            },
        )
    assert response.status_code == 404
    records = [record for record in caplog.records if hasattr(record, "http_access")]
    assert len(records) == 1
    encoded = RuntimeLogFormatter().format(records[0])
    assert "querysecret" not in encoded and "bodysecret" not in encoded
    event = json.loads(encoded)
    assert (event["event"], event["status"], event["client_ip"], event["x_real_ip"]) == (
        "http_access",
        404,
        "203.0.113.10",
        ["192.0.2.7"],
    )
    assert event["request_url"] == "/missing"
    assert event["message"] == "GET /missing → 404"
    assert event["route"] is None
    assert event["user_agent"] == "Everunfold-Log-Test/1.0"
    assert event["outcome"] == "completed" and event["duration_ms"] >= 0
    assert len(event["request_id"]) == 32

    monkeypatch.setenv("EVERUNFOLD_LOG_FORMAT", "text")
    plain = RuntimeLogFormatter().format(records[0])
    assert "[fastapi] http_access" in plain
    assert "GET /missing → 404" in plain
    assert '"client_ip": "203.0.113.10"' in plain
    assert "querysecret" not in plain and "bodysecret" not in plain
    assert "\n" not in plain


def test_access_severity_and_application_codes_do_not_depend_on_a_plugin(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("EVERUNFOLD_LOG_FORMAT", raising=False)
    app = create_app()

    @app.get("/log-test/known")
    def known() -> None:
        raise AuthFailure(422, 42230, "字体文件损坏或无法读取")

    @app.get("/log-test/unknown")
    def unknown() -> None:
        raise AuthFailure(503, 50330, "private_exception_payload")

    target = "uvicorn.error.everunfold.http"
    caplog.set_level(logging.INFO, logger=target)
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/log-test/known?token=private_query").status_code == 422
        caplog.set_level(logging.ERROR, logger=target)
        assert client.get("/log-test/unknown").status_code == 503
    lines = [RuntimeLogFormatter().format(r) for r in caplog.records if hasattr(r, "http_access")]
    assert len(lines) == 3 and "private_" not in "".join(lines)
    ok, rejected, failed = map(json.loads, lines)
    assert ok["level"] == "info" and "error_code" not in ok
    assert (rejected["level"], rejected["error_code"], rejected["error_reason"]) == (
        "warning",
        42230,
        "字体文件损坏或无法读取",
    )
    assert (failed["level"], failed["error_code"]) == ("error", 50330)
    assert "error_reason" not in failed


def test_sync_id_can_trace_an_unmatched_route_without_trusting_arbitrary_headers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="uvicorn.error.everunfold.http")
    sync_id = str(uuid4())
    name = "X-Everunfold-Sync-Id"
    with TestClient(create_app()) as client:
        for headers, expected in (
            ([(name, sync_id)], sync_id),
            ([(name, "private-malformed")], None),
            ([(name, sync_id), (name, sync_id)], None),
            ([], None),
        ):
            caplog.clear()
            response = client.post("/missing/internal-route", headers=headers)
            assert response.status_code == 404
            assert response.headers.get(name) == expected
            record = next(r for r in caplog.records if hasattr(r, "http_access"))
            access = getattr(record, "http_access", {})
            assert access.get("sync_request_id") == expected
            assert access["route"] is None and "sync_operation" not in access
            assert len(access["request_id"]) == 32
            assert "private-malformed" not in RuntimeLogFormatter().format(record)
