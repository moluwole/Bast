"""Search drivers: what runs a search, by backend name (`SEARCH_BACKEND`, or `backend` in `config/search.py`).

There are two kinds, because only a driver on the app's own database can join to the model's scoped query:

- an **in-database** driver (Bast's `database`) is handed the scoped query and matches and ranks inside it, so it
  never sees a row the caller may not;
- an **external** driver (Bast's `memory`; OpenSearch, Elasticsearch, RediSearch and packages) keeps its own index
  of `Entry`s and answers a query with `Candidate`s inside one organization. Bast then re-loads every candidate
  through the model's scoped query (`bast.search.reload`), so a candidate the caller may not see never becomes a hit.
  Facets are counted by the driver, so a model that has both facets and a registered policy scope is refused at
  startup on an external driver (the counts would reveal records the caller cannot see).

A driver is built by a factory, called with the text-search language: Bast's own (`database`, `memory`), one
registered with `register_driver`, or one a package names in the `bast.search.drivers` entry-point group. Every
driver must pass `bast.testing.search.DriverSuite`."""

import importlib.metadata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, Protocol

from bast.errors import ConfigurationError
from bast.search.terms import Terms

if TYPE_CHECKING:
    from bast._context import Context
    from bast.models.query import Query

ENTRY_POINT_GROUP: Final = "bast.search.drivers"


@dataclass(frozen=True)
class EntryKey:
    """Which entry: a record's own fields are source `""`, passage 0."""

    model: str
    """The model's registry name."""
    record_id: int
    source: str = ""
    passage: int = 0


@dataclass(frozen=True)
class Entry:
    """What an external driver indexes for one record (its own fields: source `""`, passage 0)."""

    model: str
    record_id: int
    organization_id: int | None
    """The record's organization; None for a global model."""
    texts: tuple[str | None, ...]
    """The text of weight classes 1 to 4, class 1 weighing most (None where a class has no text)."""
    values: Mapping[str, object] = field(default_factory=lambda: dict[str, object]())
    """The record's filter and facet columns, by column name, as the record holds them. A global model whose rows belong
    to an organization has the column naming it too, declared in `Meta.search` or not: `filters` may name it."""
    source: str = ""
    passage: int = 0

    @property
    def key(self) -> EntryKey:
        return EntryKey(self.model, self.record_id, self.source, self.passage)


@dataclass(frozen=True)
class RankedEntry:
    """A record's best matching entry, as an in-database driver ranked it."""

    record_id: int
    score: float
    source: str
    passage: int
    texts: tuple[str | None, ...]
    """`text_1` to `text_4`."""


@dataclass(frozen=True)
class Candidate:
    """A record an external driver found: its best matching entry, with the entry's texts (for the snippet)."""

    record_id: int
    score: float
    source: str
    passage: int
    texts: tuple[str | None, ...]


class InDatabaseDriver(Protocol):
    """A driver that searches inside the app's own database, built on the model's scoped query."""

    kind: ClassVar[Literal["in_database"]]

    async def search(
        self, query: "Query[Any]", ctx: "Context", terms: Terms, *, offset: int, limit: int
    ) -> list[RankedEntry]:
        """At most `limit` records' best entries that match `terms` among the records `query` allows in `ctx`,
        from the `offset`th on, best first (ties by record id)."""
        ...

    async def facets(
        self, query: "Query[Any]", ctx: "Context", terms: Terms, fields: Mapping[str, str]
    ) -> dict[str, dict[str, int]]:
        """For each facet (output name to column), how many of those matched records have each value."""
        ...


class ExternalDriver(Protocol):
    """A driver with an index of its own. Bast re-loads what it finds through the model's scoped query."""

    kind: ClassVar[Literal["external"]]

    async def index(self, entries: Sequence[Entry]) -> None:
        """Add `entries`, each replacing the entry of the same key."""
        ...

    async def remove(self, keys: Sequence[EntryKey]) -> None:
        """Remove the entries of `keys` (a key with no entry is no error). A deleted record is removed by its own
        fields' key (source `""`, passage 0): records have no other entries yet; once documents add passages, a
        record's removal will need to take every entry of the record."""
        ...

    async def query(
        self,
        model: str,
        terms: Terms,
        organization_id: int | None,
        filters: Mapping[str, object],
        limit: int,
        offset: int,
    ) -> list[Candidate]:
        """At most `limit` records of `model` in `organization_id` (None: the global model's; a tenant model is never
        asked with None, a caller with no organization gets an empty page without the driver) whose entries match
        every word and phrase of `terms` and whose values equal `filters` (column to value: any column of
        `Entry.values`), from the `offset`th
        on: one candidate per record, its best entry, best first (ties by record id)."""
        ...

    async def facets(
        self,
        model: str,
        terms: Terms,
        organization_id: int | None,
        filters: Mapping[str, object],
        fields: Mapping[str, str],
    ) -> dict[str, dict[str, int]]:
        """For each facet (output name to column), how many of the records `query` finds for the same `model`, `terms`,
        `organization_id` and `filters` have each value:
        at most 50 values, the most frequent first (ties by value), nulls not counted; `true`/`false` for a bool.
        Only called for a model with no policy scope."""
        ...

    async def highest_id(self, model: str, organization_id: int | None) -> int | None:
        """The largest record id `model` has an entry for in `organization_id` (None: the global model's), whether
        that record still exists or not; None when it holds none. A reindex reads it when it is queued, to clear
        the entries of records deleted behind Bast's back past the last one left."""
        ...

    async def clear(self, model: str, organization_id: int | None, *, through_id: int | None = None) -> None:
        """Remove every entry of `model` in `organization_id` (None: the global model's) whose record id is at most
        `through_id` (None: every entry), whether that record still exists or not: by the id range, never by a list
        of live records, so the entry of a record deleted behind Bast's back goes too. An entry past `through_id`
        (a record saved since the reindex read its bounds) stays."""
        ...


type Driver = InDatabaseDriver | ExternalDriver
type DriverFactory = Callable[[str], Driver]
"""Builds a driver; called with the text-search language (one of `bast.search.config.LANGUAGES`)."""

_registered: dict[str, DriverFactory] = {}


def register_driver(name: str, factory: DriverFactory) -> None:
    """Make backend `name` build its driver with `factory`. Registering a name that is already registered or built
    in replaces it; entry points never shadow a built-in."""
    _registered[name] = factory


def _database(language: str) -> Driver:
    from bast.search.database import DatabaseDriver

    return DatabaseDriver(language)


def _memory(language: str) -> Driver:
    from bast.search.drivers.memory import MemoryDriver

    return MemoryDriver()


_BUILT_IN: Final[dict[str, DriverFactory]] = {"database": _database, "memory": _memory}


def driver_factory(name: str) -> DriverFactory:
    """The factory for backend `name`; `ConfigurationError` naming the installed backends when there is none."""
    if name in _registered:
        return _registered[name]
    if name in _BUILT_IN:
        return _BUILT_IN[name]  # before entry points: a package cannot shadow a built-in
    entry_points = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    for entry_point in entry_points:
        if entry_point.name == name:
            try:
                return entry_point.load()
            except Exception as error:
                raise ConfigurationError(
                    f"The search backend {name!r} could not be loaded from its {ENTRY_POINT_GROUP!r} entry point "
                    f"({type(error).__name__}: {error})"
                ) from error
    installed = sorted({*_registered, *_BUILT_IN, *(e.name for e in entry_points)})
    raise ConfigurationError(f"Unknown search backend {name!r} (installed: {', '.join(installed)})")


__all__ = [
    "Candidate",
    "Driver",
    "DriverFactory",
    "Entry",
    "EntryKey",
    "ExternalDriver",
    "InDatabaseDriver",
    "RankedEntry",
    "driver_factory",
    "register_driver",
]
