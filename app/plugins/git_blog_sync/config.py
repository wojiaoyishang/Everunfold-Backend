"""Configuration accepted from authorized editors and scoped credentials for repository reads."""

import base64
import hashlib
import hmac
import os
import re
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from pydantic import Field, SecretStr, field_validator

from app.core.config import Settings
from app.modules.auth.service import AuthFailure
from app.plugin_sdk import PublicModel

from .patterns import validate_patterns

PLUGIN_ID = "core.git-blog-sync"
Provider = Literal["github", "gitee"]
Status = Literal["idle", "queued", "synced", "failed"]


class SaveRule(PublicModel):
    revision: int = Field(ge=0)
    provider: Provider
    repository: str = Field(min_length=3, max_length=255)
    branch: str = Field(min_length=1, max_length=255)
    paths: list[str] = Field(min_length=1, max_length=32)
    enabled: bool
    webhook_secret: SecretStr | None = Field(default=None, max_length=1024)
    access_token: SecretStr | None = Field(default=None, max_length=4096)

    @field_validator("repository")
    @classmethod
    def repository_name(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value) or any(
            part in {".", ".."} for part in value.split("/")
        ):
            raise ValueError("请填写 owner/repository 格式的仓库名称")
        return value.lower()

    @field_validator("branch")
    @classmethod
    def branch_name(cls, value: str) -> str:
        if (
            value in {"@", "HEAD"}
            or value.startswith("-")
            or value.endswith(".")
            or any(c.isspace() or ord(c) < 32 or c in "\x7f~^:?*[\\" for c in value)
            or ".." in value
            or "@{" in value
            or any(
                not part or part.startswith(".") or part.endswith(".lock")
                for part in value.split("/")
            )
        ):
            raise ValueError("请填写 Git 分支名")
        return value

    @field_validator("paths")
    @classmethod
    def path_rules(cls, value: list[str]) -> list[str]:
        return list(validate_patterns(tuple(value)))


class RuleView(PublicModel):
    id: UUID
    revision: int
    provider: Provider
    repository: str
    branch: str
    paths: list[str]
    enabled: bool
    secret_configured: bool
    token_configured: bool
    status: Status
    last_error: str | None
    last_synced_commit: str | None


class RuleList(PublicModel):
    rules: list[RuleView]


class SyncFile(PublicModel):
    path: str
    draft_id: UUID
    revision: int
    current_revision: int
    conflict: bool


class FileList(PublicModel):
    files: list[SyncFile]


class HookResult(PublicModel):
    status: Literal["queued", "ignored", "duplicate", "ping"]


class DeleteResult(PublicModel):
    deleted: bool


@dataclass(frozen=True)
class SyncSource:
    id: UUID
    provider: Provider
    repository: str
    branch: str
    paths: tuple[str, ...]
    access_token: str | None = field(repr=False)
    generation: int = 0


def cipher(settings: Settings, identity: UUID, name: str) -> Fernet:
    master = os.environ.get(settings.auth.application_master_key_env, "")
    if not 43 <= len(master) <= 256:
        raise AuthFailure(503, 50389, "请先配置后端应用主密钥")
    domain = f"everunfold.git-blog-sync.v1:{identity}:{name}".encode()
    return Fernet(base64.urlsafe_b64encode(hmac.digest(master.encode(), domain, hashlib.sha256)))


def read_secret(settings: Settings, identity: UUID, name: str, stored: str | None) -> str | None:
    if not stored:
        return None
    try:
        return cipher(settings, identity, name).decrypt(stored.encode()).decode()
    except InvalidToken as exc:
        raise AuthFailure(503, 50389, "无法解密仓库凭据，请重新保存") from exc
