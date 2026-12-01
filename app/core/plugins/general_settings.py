"""Plugin callbacks compose a fresh, node-scoped admin page description."""

from collections.abc import Callable, Sequence
from inspect import iscoroutinefunction

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.content.models import SiteSettings
from app.modules.settings.general_schemas import (
    GeneralComponent,
    GeneralMenu,
    GeneralMeta,
    GeneralPage,
    GeneralPatch,
    GeneralSection,
    GeneralValues,
)

PRIVATE_KEY = "_general_settings"


def binding_key(side: str, node: str, owner: str, page_id: str) -> str:
    return (
        f"backend/{owner}/{page_id}" if side == "backend" else f"frontend/{node}/{owner}/{page_id}"
    )


async def read_backend_general_values(
    session: AsyncSession, owner: str, page_id: str
) -> GeneralValues:
    """Read a trusted backend plugin's saved fields using its request or Worker session."""
    site = await session.get(SiteSettings, 1)
    key = binding_key("backend", "", owner, page_id)
    stored = site.data.get(PRIVATE_KEY, {}) if site else {}
    return GeneralValues.model_validate(stored.get(key, {"revision": 1, "values": {}}))


class Sections:
    def __init__(self, page: GeneralPage, owner: str) -> None:
        self._page = page
        self._owner = owner

    def list(self) -> tuple[GeneralSection, ...]:
        return tuple(s.model_copy(deep=True) for s in sorted(self._page.sections, key=_order))

    def add(self, section: GeneralSection) -> None:
        if (
            not section.id.startswith(self._owner + ".")
            or any(s.id == section.id for s in self._page.sections)
            or len(self._page.sections) >= 128
        ):
            raise ValueError("invalid or duplicate contributed section")
        self._page.sections.append(section.model_copy(deep=True))


def _order(item: GeneralSection | GeneralComponent) -> tuple[int, str]:
    return item.order, item.id


class Components:
    def __init__(self, page: GeneralPage, owner: str, added: list[str]) -> None:
        self._page = page
        self._owner = owner
        self._added = added

    def list(self) -> tuple[GeneralComponent, ...]:
        return tuple(c.model_copy(deep=True) for c in sorted(self._page.components, key=_order))

    def get(self, component_id: str) -> GeneralComponent | None:
        return next((c for c in self.list() if c.id == component_id), None)

    def add(self, component: GeneralComponent) -> None:
        if (
            not component.id.startswith(self._owner + ".")
            or self.get(component.id)
            or not any(s.id == component.section for s in self._page.sections)
            or len(self._page.components) >= 512
        ):
            raise ValueError("invalid contributed setting, section or namespace")
        self._page.components.append(component.model_copy(deep=True))
        self._added.append(component.id)

    def update(self, component_id: str, patch: GeneralPatch) -> None:
        for index, component in enumerate(self._page.components):
            if component.id == component_id:
                self._page.components[index] = GeneralComponent.model_validate(
                    {**component.model_dump(), **patch.model_dump(exclude_none=True)}
                )
                return
        raise KeyError(component_id)


class SettingsPage:
    def __init__(self, page: GeneralPage, owner: str, added: list[str]) -> None:
        self.sections = Sections(page, owner)
        self.components = Components(page, owner, added)


class GeneralSettings:
    def __init__(self, pages: Sequence[GeneralPage], owner: str) -> None:
        self._pages = {p.menu.meta.page_id: p for p in pages}
        self._owner = owner
        self._added: dict[str, list[str]] = {}

    def register(self, menu: GeneralMenu) -> SettingsPage:
        """Create an owned general settings template under the host's settings menu."""
        page_id = menu.meta.page_id
        if not page_id.startswith(f"backend.{self._owner}.") or page_id in self._pages:
            raise ValueError("invalid or duplicate backend settings page")
        if len(self._pages) >= 200:
            raise ValueError("too many settings pages")
        page = GeneralPage(menu=menu.model_copy(deep=True))
        self._pages[page_id] = page
        return SettingsPage(page, self._owner, self._added.setdefault(page_id, []))

    def snapshot(self) -> tuple[GeneralPage, ...]:
        return tuple(p.model_copy(deep=True) for p in self._pages.values())

    def added_fields(self, page_id: str) -> frozenset[str]:
        return frozenset(self._added.get(page_id, ()))

    def menus(self) -> tuple[GeneralMenu, ...]:
        return tuple(p.menu.model_copy(deep=True) for p in self._pages.values())

    def page(self, meta: GeneralMeta) -> SettingsPage | None:
        page = self._pages.get(meta.page_id)
        return (
            SettingsPage(page, self._owner, self._added.setdefault(meta.page_id, []))
            if page
            else None
        )


class GeneralSettingsRegistry:
    def __init__(self, check_open: Callable[[], None]) -> None:
        self._check_open = check_open
        self.callbacks: list[Callable[[GeneralSettings], None]] = []

    def extend(self, callback: Callable[[GeneralSettings], None]) -> None:
        self._check_open()
        if (
            not callable(callback)
            or iscoroutinefunction(callback)
            or iscoroutinefunction(type(callback).__call__)
        ):
            raise ValueError("expected general settings contribution")
        self.callbacks.append(callback)
