"""Search's own rules: off costs nothing, its drivers stay behind the pipeline, and its paths build on the scoped query.

- Search is not loaded at module level outside search itself (`bast.search`, its module `bast.modules.search`
  and its testing helpers): with the feature off, `import bast` and every app import none of it. Imports inside
  functions and under `if TYPE_CHECKING:` do not count, since they never run while a module loads.
- The drivers, the two search paths (`bast.search.database`, `bast.search.reload`) and `search()` across
  models (`bast.search.across`) import no door, nor the push side of subscriptions, the app or the CLI, by any
  import: they serve `Model.search`, which runs inside an action's context, and never answer a call of their own.
  The doors and the push side are the ones `test_doors.py` names (`DOORS`, `PUSH_SIDE`), read from there.
- `bast.search.database` and `bast.search.reload` import `bast.models.query`, where `Query.scoped_select` and
  `Query.get` live: hits are matched inside, or re-loaded through, the model's scoped query. An import is only a
  tripwire; `tests/search/test_scoping_paths.py` checks the scoping itself.

Each rule is also run against planted violations (`fixtures/search_tree`, read as if it were `bast`), so none
passes vacuously. See `tests/architecture/__init__.py`: do not edit these rules to make a change pass.
"""

from collections.abc import Iterable
from pathlib import Path

import pytest

from tests.architecture._bast import bast_imports, bast_modules, describe, is_under
from tests.architecture._imports import ImportEdge, modules, scan
from tests.architecture.test_doors import DOORS, PUSH_SIDE

PLANTED_DIR = Path(__file__).resolve().parent / "fixtures" / "search_tree"

# The modules that may import `bast.search` at module level: search itself, the module that installs it, and the
# testing helpers for apps with search on (imported only by such apps' tests).
SEARCH_LOADERS = ("bast.search", "bast.modules.search", "bast.testing.search", "bast.testing._search_suite")

# Where calls come in, and what assembles them: every door and the push side as test_doors.py names them, the
# pipeline doors serve through (`bast.doors`), the MCP package, and the app and the CLI.
DOOR_SIDE = (*sorted(DOORS), *sorted(PUSH_SIDE), "bast.mcp", "bast.doors", "bast.app", "bast.cli")

# The code that reads search's index and turns it into records.
SEARCH_RUNTIME = ("bast.search.drivers", "bast.search.database", "bast.search.reload", "bast.search.across")

# The search paths that must build on the scoped query, and where it lives.
SCOPED_PATHS = ("bast.search.database", "bast.search.reload")
SCOPED_QUERY = "bast.models.query"


def _planted() -> list[ImportEdge]:
    return scan(PLANTED_DIR, "bast")


def search_loaded_at_module_level(edges: Iterable[ImportEdge]) -> list[ImportEdge]:
    """Every module-level import of `bast.search` by a module outside `SEARCH_LOADERS`."""
    return [
        e
        for e in edges
        if e.kind == "module" and is_under(e.target, "bast.search") and not is_under(e.source, *SEARCH_LOADERS)
    ]


def search_runtime_door_imports(edges: Iterable[ImportEdge]) -> list[ImportEdge]:
    """Every import, of any kind, of a door, the app or the CLI by search's drivers and paths."""
    return [e for e in edges if is_under(e.source, *SEARCH_RUNTIME) and is_under(e.target, *DOOR_SIDE)]


def paths_without_scoped_query(edges: Iterable[ImportEdge], known: frozenset[str]) -> list[str]:
    """The search paths that do not import `bast.models.query` (refusing a path that is not a module at all)."""
    missing = [path for path in SCOPED_PATHS if path not in known]
    if missing:
        raise ValueError(f"no module {', '.join(missing)}: the rule would check nothing")
    importing = {e.source for e in edges if e.target == SCOPED_QUERY}
    return [path for path in SCOPED_PATHS if path not in importing]


def test_search_is_not_loaded_at_module_level() -> None:
    found = search_loaded_at_module_level(bast_imports())
    assert not found, "Only search itself imports bast.search when a module loads:\n" + "\n".join(map(describe, found))


def test_search_is_not_loaded_at_module_level_catches_a_planted_import() -> None:
    found = search_loaded_at_module_level(_planted())
    assert [(e.source, e.target) for e in found] == [("bast.eager", "bast.search")]  # not lazy.py, not modules.search


def test_search_drivers_import_no_door() -> None:
    found = search_runtime_door_imports(bast_imports())
    assert not found, "Search's drivers and paths import no door:\n" + "\n".join(map(describe, found))


def test_search_drivers_import_no_door_catches_a_planted_import() -> None:
    found = search_runtime_door_imports(_planted())
    assert sorted((e.source, e.target, e.kind) for e in found) == [
        ("bast.search.across", "bast.mcp.door", "function"),
        ("bast.search.drivers.leaky", "bast.rest", "function"),
        ("bast.search.drivers.pushy", "bast._graphql_subscriptions", "function"),
        ("bast.search.drivers.pushy", "bast.realtime.connection", "function"),
        ("bast.search.drivers.pushy", "bast.realtime.graphql_ws", "function"),
        ("bast.search.drivers.pushy", "bast.realtime.runtime", "function"),
        ("bast.search.drivers.pushy", "bast.views.pages", "function"),
    ]


@pytest.mark.parametrize("door", sorted({*DOORS, *PUSH_SIDE, "bast.doors", "bast.app", "bast.cli"}))
def test_search_drivers_import_no_door_names_every_door(door: str) -> None:
    """Each door, push-side module, the app and the CLI is one the rule forbids, and a real module (so dropping
    one, or a renamed door, fails here)."""
    assert door in bast_modules()
    planted = ImportEdge("bast.search.drivers.planted", door, (), "type_checking", 1)
    assert search_runtime_door_imports([planted]) == [planted]


def test_search_paths_build_on_the_scoped_query() -> None:
    assert paths_without_scoped_query(bast_imports(), bast_modules()) == []


def test_search_paths_build_on_the_scoped_query_catches_a_planted_path() -> None:
    planted = frozenset(modules(PLANTED_DIR, "bast"))
    assert paths_without_scoped_query(_planted(), planted) == ["bast.search.reload"]


def test_search_paths_build_on_the_scoped_query_refuses_a_missing_path() -> None:
    planted = frozenset(modules(PLANTED_DIR, "bast")) - {"bast.search.reload"}
    with pytest.raises(ValueError, match=r"no module bast\.search\.reload"):
        paths_without_scoped_query(_planted(), planted)
