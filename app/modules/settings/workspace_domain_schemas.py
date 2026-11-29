"""Site-wide selection of the dedicated remote administration domain."""

from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from app.core.schemas import PublicModel
from app.core.workspace_address import validate_template


class WorkspaceDomainChoice(PublicModel):
    mode: Literal["deployment", "custom", "disabled"]
    template: str | None = Field(default=None, max_length=300)

    @field_validator("template")
    @classmethod
    def normalized(cls, value: str | None) -> str | None:
        return validate_template(value) if value is not None else None

    @model_validator(mode="after")
    def custom_template(self) -> Self:
        if (self.mode == "custom") != (self.template is not None):
            raise ValueError("只有自定义模式需要填写域名模板")
        return self


class SaveWorkspaceDomain(WorkspaceDomainChoice):
    expected_revision: int = Field(ge=0, strict=True)


class WorkspaceDomainState(WorkspaceDomainChoice):
    revision: int = Field(ge=0)
    deployment_template: str | None
    effective_template: str | None
