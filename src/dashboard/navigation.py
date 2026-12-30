"""The pages of the navigation. Each route module adds its own, so the layout stays as it is."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


__all__: list[str] = ["Navigation", "Page", "Section"]


class Section(StrEnum):
    """The groups of the navigation, in the order in which they are shown."""

    RESEARCH = "Research"
    TRADING = "Trading"
    SYSTEM = "System"


@dataclass(frozen=True)
class Page:
    """One entry of the navigation."""

    title: str
    path: str
    section: Section


class Navigation:
    """The registry of pages."""

    def __init__(self) -> None:
        self._pages: list[Page] = []

    def add(self, *pages: Page) -> None:
        """Register pages. A path can be registered once."""
        for page in pages:
            if any(known.path == page.path for known in self._pages):
                msg = f"The page {page.path} is registered twice"
                raise ValueError(msg)
            self._pages.append(page)

    def sections(self) -> list[tuple[Section, list[Page]]]:
        """The sections that have pages, each with its pages."""
        grouped = [(section, [page for page in self._pages if page.section is section]) for section in Section]
        return [(section, pages) for section, pages in grouped if pages]
