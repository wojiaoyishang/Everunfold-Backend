"""Private, declarative admin settings. Descriptors never contain stored values."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, StringConstraints, model_validator

from app.core.schemas import PublicModel

SettingId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]*(\.[a-z0-9_-]+)*$", max_length=160)]
Label = Annotated[str, StringConstraints(min_length=1, max_length=160, strip_whitespace=True)]
Permission = Annotated[str, Field(pattern=r"^[a-z][a-z_-]*:[a-z][a-z_-]*$", max_length=100)]
Order = Annotated[int, Field(ge=-100000, le=100000)]
Value = (
    Annotated[str, Field(max_length=8192, strict=True)]
    | Annotated[bool, Field(strict=True)]
    | Annotated[int, Field(strict=True, ge=-9007199254740991, le=9007199254740991)]
)


class GeneralMeta(PublicModel):
    page_id: SettingId
    schema_version: Literal[1] = 1


class GeneralMenu(PublicModel):
    type: Literal["general-settings"] = "general-settings"
    meta: GeneralMeta
    label: Label
    icon: SettingId
    permission: Permission


class GeneralSection(PublicModel):
    id: SettingId
    label: Label
    order: Order = 100


class GeneralComponent(PublicModel):
    id: SettingId
    section: SettingId
    kind: Literal["field", "panel", "status", "action"]
    label: Label
    help: str = Field(default="", max_length=512)
    order: Order = 100
    control: SettingId
    value_type: Literal["string", "boolean", "integer"] | None = None
    choices: list[Label] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def compatible(self) -> Self:
        builtin = {
            "form.text": "string",
            "form.textarea": "string",
            "form.select": "string",
            "form.boolean": "boolean",
            "form.number": "integer",
        }
        if (self.kind == "field") != (self.value_type is not None):
            raise ValueError("only fields have a value type")
        if self.control.startswith("form.") and (
            self.control not in builtin or self.value_type != builtin[self.control]
        ):
            raise ValueError("incompatible built-in control")
        if (
            len(set(self.choices)) != len(self.choices)
            or (self.control == "form.select" and not self.choices)
            or (self.choices and self.value_type != "string")
        ):
            raise ValueError("invalid field choices")
        return self


class GeneralPage(PublicModel):
    menu: GeneralMenu
    sections: list[GeneralSection] = Field(default_factory=list, max_length=128)
    components: list[GeneralComponent] = Field(default_factory=list, max_length=512)

    @model_validator(mode="after")
    def consistent(self) -> Self:
        ids = {s.id for s in self.sections}
        if (
            len(ids) != len(self.sections)
            or len({c.id for c in self.components}) != len(self.components)
            or any(c.section not in ids for c in self.components)
        ):
            raise ValueError("duplicate or unresolved general settings entry")
        return self


class GeneralPatch(PublicModel):
    label: Label | None = None
    help: str | None = Field(default=None, max_length=512)
    order: Order | None = None
    control: SettingId | None = None


class GeneralEdit(PublicModel):
    page_id: SettingId
    section: GeneralSection | None = None
    component: GeneralComponent | None = None
    target: SettingId | None = None
    patch: GeneralPatch | None = None

    @model_validator(mode="after")
    def one_operation(self) -> Self:
        if sum(v is not None for v in (self.section, self.component, self.patch)) != 1 or (
            self.target is None
        ) != (self.patch is None):
            raise ValueError("expected one general settings operation")
        return self


class GeneralManifest(PublicModel):
    pages: list[GeneralPage] = Field(default_factory=list, max_length=100)
    edits: list[GeneralEdit] = Field(default_factory=list, max_length=512)

    @model_validator(mode="after")
    def unique_pages(self) -> Self:
        if len({p.menu.meta.page_id for p in self.pages}) != len(self.pages):
            raise ValueError("duplicate general settings page")
        return self


class GeneralSource(PublicModel):
    owner: SettingId
    side: Literal["backend", "frontend"]
    build: str = Field(pattern="^[a-f0-9]{64}$")
    fields: list[SettingId]


class GeneralCatalog(PublicModel):
    backend_page_owners: dict[str, str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    node_id: str
    source_epoch: UUID
    pages: list[GeneralPage]
    sources: dict[str, list[GeneralSource]]


class GeneralValues(PublicModel):
    revision: int = Field(ge=1)
    values: dict[SettingId, Value]


class GeneralSave(PublicModel):
    expected_revision: int = Field(ge=1)
    source_epoch: UUID
    expected_build: str = Field(pattern="^[a-f0-9]{64}$")
    changes: dict[SettingId, Value] = Field(min_length=1, max_length=128)
