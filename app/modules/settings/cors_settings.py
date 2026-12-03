"""Private, revisioned additions to the backend browser origin allowlist."""

import re
from typing import Annotated, Any

from pydantic import AfterValidator, Field, HttpUrl, field_validator

from app.core.schemas import PublicModel


def browser_origin(value: str) -> str:
    value = value.strip()
    if not re.fullmatch(r"https?://[^\s/@?#*\\%]+/?", value, flags=re.IGNORECASE):
        raise ValueError("请输入完整的 HTTP 或 HTTPS 来源，仅包含协议、主机和可选端口")
    return str(HttpUrl(value)).rstrip("/")


Origin = Annotated[str, Field(max_length=512), AfterValidator(browser_origin)]
STORE_KEY = "_browser_cors"


class BrowserOrigins(PublicModel):
    allowed_origins: list[Origin] = Field(default_factory=list, max_length=64)

    @field_validator("allowed_origins")
    @classmethod
    def distinct(cls, origins: list[str]) -> list[str]:
        return sorted(set(origins))


class SaveBrowserOrigins(BrowserOrigins):
    expected_revision: int = Field(ge=0)


class BrowserOriginState(BrowserOrigins):
    revision: int = Field(default=0, ge=0)


class BrowserOriginSettings(BrowserOriginState):
    deployment_origins: list[str]
    node_origins: list[str]


def configured_origins(data: dict[str, Any]) -> BrowserOriginState:
    return BrowserOriginState.model_validate(data.get(STORE_KEY, {}))
