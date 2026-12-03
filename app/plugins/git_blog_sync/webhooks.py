"""Verify raw webhook bytes, then extract only a repository push notification."""

import base64
import hashlib
import hmac
import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app.modules.auth.service import AuthFailure

from .config import Provider

MAX_BODY = 2 * 1024 * 1024


def denied() -> AuthFailure:
    return AuthFailure(403, 40389, "Webhook 身份校验失败")


def payload(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise AuthFailure(400, 40089, "Webhook JSON 格式无效") from exc
    if not isinstance(data, dict):
        raise AuthFailure(400, 40089, "Webhook JSON 格式无效")
    return data


def gitee_signature(token: str, stamp: str, secret: bytes) -> bool:
    if not re.fullmatch(r"[0-9]{10}|[0-9]{13}", stamp):
        return False
    seconds = int(stamp) / (1000 if len(stamp) == 13 else 1)
    if abs(time.time() - seconds) > 300:
        return False
    signed = hmac.digest(secret, stamp.encode() + b"\n" + secret, "sha256")
    return hmac.compare_digest(token.encode(), base64.b64encode(signed))


@dataclass(frozen=True)
class Notification:
    event: str
    delivery: str
    repository: str
    ref: str
    after: str
    deleted: bool


def verify(
    provider: Provider, secret: str, headers: Mapping[str, str], body: bytes
) -> Notification:
    if not secret:
        raise denied()
    key = secret.encode()
    if provider == "github":
        expected = "sha256=" + hmac.new(key, body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(
            headers.get("x-hub-signature-256", "").encode(), expected.encode()
        ):
            raise denied()
        data = payload(body)
        event = headers.get("x-github-event", "").lower()
        delivery = headers.get("x-github-delivery", "")
    else:
        # Gitee supports both a shared password and its timestamp-HMAC signature mode.
        token = headers.get("x-gitee-token", "")
        data = payload(body)
        if not token and isinstance(data.get("password"), str):
            token = data["password"]
        if not (
            hmac.compare_digest(token.encode(), key)
            or gitee_signature(token, headers.get("x-gitee-timestamp", ""), key)
        ):
            raise denied()
        event = headers.get("x-gitee-event", "").lower()
        delivery = headers.get("x-gitee-delivery", "")
    repo = data.get("repository")
    full_name = repo.get("full_name") if isinstance(repo, dict) else None
    # Discard credentials, clone URLs and commit-provided paths alongside the raw body.
    return Notification(
        event=event,
        delivery=hashlib.sha256(delivery.encode() or body).hexdigest(),
        repository=full_name.lower() if isinstance(full_name, str) else "",
        ref=str(data.get("ref", "")),
        after=str(data.get("after", "")),
        deleted=data.get("deleted") is True,
    )


def accepts(notification: Notification, provider: Provider, repository: str, branch: str) -> bool:
    return (
        notification.event == ("push" if provider == "github" else "push hook")
        and notification.repository == repository
        and notification.ref == f"refs/heads/{branch}"
        and re.fullmatch(r"(?:[A-Fa-f0-9]{40}|[A-Fa-f0-9]{64})", notification.after) is not None
        and bool(notification.after.strip("0"))
        and not notification.deleted
    )
