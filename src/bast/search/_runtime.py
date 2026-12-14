"""The search runtime the `search` feature installs (`bast.hooks.Hooks.search`)."""

from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from bast.search.drivers import Driver


@dataclass(frozen=True)
class SearchRuntime:
    backend: str
    """The backend's name: `database` (the app's database's own full-text search), `memory`, or one a package
    registers (`bast.search.drivers`)."""
    language: str
    """The text-search language, one of `bast.search.config.LANGUAGES`."""

    @cached_property
    def driver(self) -> "Driver":
        """The backend's driver, built on first use (the `memory` backend's index lives in it)."""
        from bast.search.drivers import driver_factory

        return driver_factory(self.backend)(self.language)
