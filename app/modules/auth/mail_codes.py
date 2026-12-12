"""Protect short-lived mail codes at rest with a key bound to the challenge and purpose."""

import base64
import hashlib
import hmac
import os
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import AuthConfig
from app.modules.auth.service import AuthFailure


def _key(config: AuthConfig, purpose: str, identity: UUID, usage: str) -> bytes:
    master = os.environ.get(config.application_master_key_env, "")
    if not 43 <= len(master) <= 256:
        raise AuthFailure(503, 50380, "验证邮件服务尚未配置应用主密钥")
    domain = f"everunfold.auth-mail.v1:{purpose}:{identity}:{usage}".encode()
    return hmac.digest(master.encode(), domain, "sha256")


def seal_code(config: AuthConfig, purpose: str, identity: UUID, code: str) -> str:
    key = _key(config, purpose, identity, "delivery")
    return "v1:" + Fernet(base64.urlsafe_b64encode(key)).encrypt(code.encode("ascii")).decode()


def open_code(config: AuthConfig, purpose: str, identity: UUID, value: str) -> str:
    if not value.startswith("v1:"):
        return ""
    key = _key(config, purpose, identity, "delivery")
    try:
        return Fernet(base64.urlsafe_b64encode(key)).decrypt(value[3:].encode()).decode("ascii")
    except (InvalidToken, UnicodeError):
        return ""


def code_digest(config: AuthConfig, purpose: str, identity: UUID, salt: str, code: str) -> str:
    data = f"{identity}:{salt}:{code}".encode()
    if not salt.startswith("v1:"):
        # Already sent before upgrade. The original code exists only in the recipient's mailbox.
        return hashlib.sha256(data).hexdigest()
    return hmac.digest(_key(config, purpose, identity, "verify"), data, "sha256").hex()
