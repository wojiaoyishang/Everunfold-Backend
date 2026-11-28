"""Node-scoped extension declarations, desired settings and process acknowledgements."""

from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from app.core.schemas import PublicModel

ID = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]*(?:\.[a-z][a-z0-9-]*)+$", max_length=100)]
Key = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
Value = Annotated[str, Field(max_length=8192, strict=True)] | Annotated[bool, Field(strict=True)]
Values = dict[str, Value]
Ids = Annotated[list[ID], Field(max_length=100)]


class NodePluginField(PublicModel):
    key: Key
    label: str = Field(min_length=1, max_length=80)
    kind: Literal["text", "url", "switch", "color", "css", "html", "select"] = "text"
    public: bool = False
    choices: list[str] = Field(default_factory=list, max_length=32)
    hint: str = Field(default="", max_length=256)

    @model_validator(mode="after")
    def select_choices(self) -> Self:
        if (self.kind == "select") != bool(self.choices) or any(
            not item or len(item) > 100 for item in self.choices
        ):
            raise ValueError("invalid selection choices")
        return self


class NodePluginForm(PublicModel):
    fields: list[NodePluginField] = Field(default_factory=list, max_length=32)
    panel_html: str = Field(default="", max_length=24000)
    companion: ID | None = None

    @model_validator(mode="after")
    def unique_fields(self) -> Self:
        keys = [field.key for field in self.fields]
        if len(set(keys)) != len(keys) or set(keys) & {"constructor", "prototype"}:
            raise ValueError("invalid or duplicate setting key")
        return self


class NodePluginPolicy(PublicModel):
    enabled: Ids = Field(default_factory=list)
    services: Ids = Field(default_factory=list)
    options: dict[str, Values] = Field(default_factory=dict, max_length=100)


class WorkerPluginState(PublicModel):
    builds: dict[ID, Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]] = Field(
        default_factory=dict, max_length=100
    )
    count: int = Field(ge=1, le=32)
    revision: int = Field(ge=0)
    enabled: Ids
    services: Ids
    error: (
        Literal["package_unavailable", "deployment_required", "reload_failed", "policy_unavailable"]
        | None
    ) = None


class PluginManagementReport(PublicModel):
    source_epoch: UUID
    server_allowed: Ids
    expected_workers: int = Field(ge=1, le=32)
    workers: list[WorkerPluginState] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def worker_total(self) -> Self:
        if sum(group.count for group in self.workers) > self.expected_workers:
            raise ValueError("unexpected worker count")
        return self


class NodePluginChange(PublicModel):
    source_epoch: UUID
    expected_revision: int = Field(ge=1)
    expected_build: str = Field(pattern="^[a-f0-9]{64}$")
    enabled: bool | None = None
    options: Values | None = Field(default=None, max_length=32)

    @model_validator(mode="after")
    def has_change(self) -> Self:
        if self.enabled is None and self.options is None:
            raise ValueError("no changes supplied")
        return self


class BackendPluginChange(PublicModel):
    expected_revision: int = Field(ge=1)
    enabled: bool
    include_dependencies: bool = False


class NodePresence(PublicModel):
    node_id: str
    base_url: str
    state: Literal["online", "stale", "offline", "rejected", "disabled", "unknown", "unconfigured"]
    checked_at: datetime
    reported_at: datetime | None = None
