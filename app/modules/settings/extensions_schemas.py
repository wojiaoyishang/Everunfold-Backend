"""Deploy-owned extension inventories and public activation preferences."""

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from app.core.schemas import PublicModel
from app.modules.pages.schemas import PageManifest
from app.modules.settings.general_schemas import GeneralManifest
from app.modules.settings.node_plugin_schemas import (
    NodePluginForm,
    NodePluginPolicy,
    PluginManagementReport,
    PluginWorkspace,
)
from app.modules.settings.urls import safe_url

PluginId = r"^[a-z][a-z0-9-]*(?:\.[a-z][a-z0-9-]*)+$"
ThemeId = r"^[a-z][a-z0-9-]*$"


class ExtensionPreferences(PublicModel):
    theme: str = Field(default="", pattern=r"^(?:[a-z][a-z0-9-]*)?$")
    disabled_plugins: list[str] = Field(default_factory=list, max_length=100)
    enabled_plugins: list[str] | None = Field(
        default=None, max_length=100, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def unique_plugins(self) -> Self:
        import re

        for identifiers in (self.disabled_plugins, self.enabled_plugins):
            if identifiers is None:
                continue
            if len(set(identifiers)) != len(identifiers) or any(
                not re.fullmatch(PluginId, item) for item in identifiers
            ):
                raise ValueError("invalid or duplicate plugin identifiers")
            identifiers.sort()
        if self.enabled_plugins is not None and self.disabled_plugins:
            raise ValueError("enabled and disabled plugin lists cannot be combined")
        return self

    def enables(self, plugin_id: str) -> bool:
        if self.enabled_plugins is not None:
            return plugin_id in self.enabled_plugins
        return plugin_id not in self.disabled_plugins

    def changed_plugins(self, before: "ExtensionPreferences") -> set[str]:
        ids = (
            set(self.enabled_plugins or ())
            | set(self.disabled_plugins)
            | set(before.enabled_plugins or ())
            | set(before.disabled_plugins)
        )
        return {
            plugin_id for plugin_id in ids if self.enables(plugin_id) != before.enables(plugin_id)
        }


class ThemeAuthor(PublicModel):
    name: str = Field(min_length=1, max_length=100)
    url: str = Field(default="", max_length=2048)

    @field_validator("name")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("author name must not be blank")
        return value.strip()

    _url = field_validator("url")(safe_url)


class InstalledTheme(PublicModel):
    id: str = Field(pattern=ThemeId)
    title: str = Field(min_length=1, max_length=80)
    version: str = Field(default="1.0.0", max_length=80)
    parent: str | None = Field(default=None, pattern=ThemeId)
    description: str = Field(default="", max_length=500)
    preview: str = Field(default="", max_length=2048)
    author: ThemeAuthor | None = None
    homepage: str = Field(default="", max_length=2048)
    repository: str = Field(default="", max_length=2048)
    license: str = Field(default="", max_length=100)
    recommended_plugins: list[Annotated[str, Field(pattern=PluginId)]] | None = Field(
        default=None, max_length=100
    )

    _urls = field_validator("preview", "homepage", "repository")(safe_url)

    @field_validator("recommended_plugins")
    @classmethod
    def unique_recommendations(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if len(set(value)) != len(value):
            raise ValueError("duplicate recommended plugin identifiers")
        return sorted(value)


class InstalledPlugin(PublicModel):
    version: str = Field(default="1.0.0", max_length=80)
    author: str = Field(default="", max_length=100)
    homepage: str = Field(default="", max_length=2048)
    license: str = Field(default="", max_length=100)
    preview: str = Field(default="", max_length=2048)
    readme: str = Field(default="", max_length=50000)
    _url = field_validator("homepage")(safe_url)

    @field_validator("preview")
    @classmethod
    def preview_reference(cls, value: str) -> str:
        if value.startswith("@"):
            from app.core.plugins.assets import parse_asset_reference

            parse_asset_reference(value, "plugin.preview")
            return value
        return safe_url(value)

    id: str = Field(pattern=PluginId)
    title: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=500)
    build: str = Field(pattern=r"^[0-9a-f]{64}$")
    page_ids: list[str] = Field(default_factory=list, max_length=100)
    components: list[str] = Field(default_factory=list, max_length=200)
    shortcodes: list[str] = Field(default_factory=list, max_length=100)


class FrontendPluginInfo(InstalledPlugin):
    workspace: PluginWorkspace | None = Field(default=None, exclude_if=lambda value: value is None)
    server_entry: bool = False
    management: NodePluginForm | None = None


class BackendPluginInfo(InstalledPlugin):
    tasks: list[str] = Field(default_factory=list, max_length=100)
    version: str = Field(pattern=r"^\d+\.\d+\.\d+(?:-[a-zA-Z0-9.-]+)?$")
    author: str = Field(default="", max_length=100)
    requires: list[Annotated[str, Field(pattern=PluginId)]] = Field(
        default_factory=list, max_length=100
    )
    captcha_providers: list[str] = Field(default_factory=list, max_length=100)
    notification_platforms: list[str] = Field(default_factory=list, max_length=100)
    widgets: list[str] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def valid_dependencies(self) -> Self:
        if self.id in self.requires or len(set(self.requires)) != len(self.requires):
            raise ValueError("invalid plugin dependencies")
        return self


class ExtensionInventory(PublicModel):
    general_settings: GeneralManifest | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    protocol: Literal["extensions-1"] = "extensions-1"
    themes: list[InstalledTheme] = Field(default_factory=list, max_length=100)
    plugins: list[FrontendPluginInfo] = Field(default_factory=list, max_length=100)
    management: PluginManagementReport | None = None
    pages: PageManifest

    @model_validator(mode="after")
    def unique_contributions(self) -> Self:
        if len({item.id for item in self.themes}) != len(self.themes) or len(
            {item.id for item in self.plugins}
        ) != len(self.plugins):
            raise ValueError("duplicate extension identifiers")
        page_ids = [page for plugin in self.plugins for page in plugin.page_ids]
        if len(set(page_ids)) != len(page_ids) or set(page_ids) != {
            page.id for page in self.pages.pages
        }:
            raise ValueError("page ownership does not match the manifest")
        by_id = {item.id: item for item in self.themes}
        for theme in self.themes:
            chain: set[str] = set()
            current: InstalledTheme | None = theme
            while current is not None:
                if current.id in chain or (current.parent and current.parent not in by_id):
                    raise ValueError("invalid theme ancestry")
                chain.add(current.id)
                current = by_id.get(current.parent or "")
        return self


class NodeExtensionInventory(PublicModel):
    node_id: str
    enabled: bool
    reported_at: datetime | None
    inventory: ExtensionInventory | None
    policy: NodePluginPolicy | None = None
    revision: int = 1
    source_epoch: str = ""
    delivery_error: str | None = None
    base_url: str = ""


class BackendContributionCounts(PublicModel):
    routes: int = Field(ge=0)
    shortcodes: int = Field(ge=0)


class ActivePluginContributions(PublicModel):
    backend: dict[str, BackendContributionCounts]
    frontend_routes: dict[str, dict[str, int]]


class ExtensionCatalog(PublicModel):
    nodes: list[NodeExtensionInventory]
    backend_plugins: list[BackendPluginInfo] = Field(default_factory=list)
    backend_in_sync: bool = True
    backend_enabled: list[str] = Field(default_factory=list)
    site_revision: int = 0


class ExtensionUsageQuery(PublicModel):
    plugin_ids: list[Annotated[str, Field(pattern=PluginId)]] = Field(min_length=1, max_length=100)


class PluginUsage(PublicModel):
    active_tasks: int = Field(default=0, ge=0)
    captcha_references: int = Field(default=0, ge=0)
    plugin_id: str
    title: str
    registered: bool
    applied_pages: int = Field(default=0, ge=0)
    published_contents: int = Field(default=0, ge=0)
    scheduled_contents: int = Field(default=0, ge=0)


class ExtensionUsage(PublicModel):
    scanned_at: datetime
    plugins: list[PluginUsage]
