"""No import-time cycle between Bast's top-level modules (`bast.models`, `bast.auth`, `bast.rest`, ...).

Module-level imports only: an import inside a function runs after every module has loaded, and a
type-only one never runs, so neither can make a cycle fail. See `tests/architecture/__init__.py`: do not
edit this rule to make a change pass.
"""

from tests.architecture._bast import bast_imports
from tests.architecture._imports import cycles


def test_no_import_time_cycle_between_top_level_modules() -> None:
    edges = bast_imports()
    assert len({e.source for e in edges}) > 100  # the whole package was scanned
    assert cycles(edges, depth=2) == []
